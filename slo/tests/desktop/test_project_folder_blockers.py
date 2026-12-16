"""Regression tests for registry cancellation and provisioning lane isolation."""

import asyncio
import sqlite3
import threading
from pathlib import Path
from uuid import uuid4

import pytest

from src.desktop.project_folders.dao import (
    CreateProjectFolderPayloadDAO,
    GetProjectFolderPayloadDAO,
    ProjectFolderLookupDAO,
)
from src.desktop.project_folders.provisioner import WorkspaceDirectoryTarget, make_workspace_directory
from src.desktop.project_folders.registry import ProjectFolderRegistry
from src.desktop.project_folders.service import ProjectFolderService


async def test_cancelled_registry_transaction_drains_before_close(tmp_path: Path) -> None:
    """Closing must not race a cancelled caller's still-running SQLite transaction."""
    registry = ProjectFolderRegistry(desktop_home=tmp_path / "desktop")
    entered, release = threading.Event(), threading.Event()

    def held_action(connection: sqlite3.Connection) -> None:
        connection.execute("SELECT 1")
        entered.set()
        assert release.wait(timeout=5)
        connection.execute("SELECT 1")

    operation = asyncio.create_task(registry._run(action=held_action))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        operation.cancel()
        closing = asyncio.create_task(registry.close())
        await asyncio.sleep(0.05)
        operation.cancel()
        await asyncio.sleep(0.05)
        assert not closing.done()
    finally:
        release.set()
        await asyncio.gather(operation, return_exceptions=True)
        await registry.close()
    await closing
    with pytest.raises(asyncio.CancelledError):
        await operation


async def test_provisioner_closes_as_workspace_thread_finishes(tmp_path: Path) -> None:
    """Close the real provisioning lane even if directory completion races cancellation."""
    desktop_home: Path = tmp_path / "desktop"
    project_home: Path = tmp_path / "project"
    project_home.mkdir()
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    directory_created: asyncio.Event = asyncio.Event()
    release_thread: threading.Event = threading.Event()

    def make_directory(target: WorkspaceDirectoryTarget) -> None:
        """Create the real directory, then hold the thread at the point of returning."""
        make_workspace_directory(target=target)
        loop.call_soon_threadsafe(directory_created.set)
        assert release_thread.wait(timeout=5)

    service: ProjectFolderService = ProjectFolderService.create(
        desktop_home=desktop_home, make_workspace_directory=make_directory
    )
    folder = await service.create_folder(
        payload=CreateProjectFolderPayloadDAO(
            request_id=uuid4(), kind="workspace", project_home=str(project_home), name="notes"
        )
    )
    try:
        async with asyncio.timeout(delay=5):
            await directory_created.wait()
            # Python 3.11 wait_for creates a separate task for to_thread. Let that
            # task finish, then close before the lane can resume from wait_for.
            thread_tasks: list[asyncio.Task[None]] = [
                task for task in asyncio.all_tasks(loop=loop) if task.get_coro().__qualname__ == "to_thread"
            ]
            release_thread.set()
            while any(not task.done() for task in thread_tasks):
                await asyncio.sleep(delay=0)
            await service.close()
    finally:
        release_thread.set()
        async with asyncio.timeout(delay=5):
            await service.close()

    assert Path(folder.folder_path).is_dir()
    with sqlite3.connect(database=desktop_home / "project-folders.db") as connection:
        assert connection.execute("SELECT state FROM project_folders").fetchall() == [("creating",)]


async def test_unexpected_workspace_error_does_not_stop_next_job(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed job stays recoverable while the next workspace reaches ready."""
    project = tmp_path / "project"
    project.mkdir()

    def maker(target: WorkspaceDirectoryTarget) -> None:
        if target.name == "broken":
            raise ValueError("secret path must not be logged")
        make_workspace_directory(target)

    service = ProjectFolderService.create(desktop_home=tmp_path / "desktop", make_workspace_directory=maker)
    first, second = uuid4(), uuid4()
    try:
        for folder_id, name in ((first, "broken"), (second, "working")):
            await service.create_folder(payload=CreateProjectFolderPayloadDAO(
                request_id=folder_id, kind="workspace", project_home=str(project), name=name
            ))
        async with asyncio.timeout(2):
            while True:
                result = await service.get_folder(payload=GetProjectFolderPayloadDAO(folder_id=second))
                if result.folder is not None and result.folder.state == "ready":
                    break
                await asyncio.sleep(0.01)
        failed = await service.get_folder(payload=GetProjectFolderPayloadDAO(folder_id=first))
        assert failed.folder is not None and failed.folder.state == "creating"
        assert str(first) in caplog.text and "ValueError" in caplog.text
        assert "secret path" not in caplog.text
        assert (tmp_path / "desktop" / "workspaces" / "project" / "working").is_dir()
    finally:
        await service.close()

async def test_snapshot_continuation_requires_pair_and_current_revision(tmp_path: Path) -> None:
    """Continuations are paired and rejected after a committed registry mutation."""
    from pydantic import ValidationError
    from src.desktop.project_folders.dao import ListProjectFoldersPayloadDAO
    from src.desktop.protocol import DesktopRequestError

    service = ProjectFolderService.create(desktop_home=tmp_path / "desktop")
    try:
        first = await service.list_page(payload=ListProjectFoldersPayloadDAO())
        cursor = uuid4()
        for args in ({"after_folder_id": cursor}, {"revision": first.revision}):
            with pytest.raises(ValidationError):
                ListProjectFoldersPayloadDAO(**args)
        valid = await service.list_page(payload=ListProjectFoldersPayloadDAO(after_folder_id=cursor, revision=first.revision))
        assert valid.revision == first.revision
        await service._registry._run(action=lambda connection: connection.execute(
            "UPDATE folder_registry_revision SET counter=counter+1"), write=True)
        with pytest.raises(DesktopRequestError) as error:
            await service.list_page(payload=ListProjectFoldersPayloadDAO(after_folder_id=cursor, revision=first.revision))
        assert error.value.error.code == "project_folder_snapshot_changed"
    finally:
        await service.close()


async def test_newer_schema_refused_without_modification_and_lock_released(tmp_path: Path) -> None:
    """A newer registry remains untouched and a failed opener does not retain flock."""
    from src.desktop.project_folders.registry import ProjectFolderRegistryUnavailable

    home = tmp_path / "desktop"
    home.mkdir()
    path = home / "project-folders.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE future_data (value TEXT)")
        connection.execute("INSERT INTO future_data VALUES ('keep')")
        connection.execute("PRAGMA user_version = 2")
    registry = ProjectFolderRegistry(desktop_home=home)
    try:
        with pytest.raises(ProjectFolderRegistryUnavailable):
            await registry.list_creating()
        with sqlite3.connect(path) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
            assert connection.execute("SELECT value FROM future_data").fetchone()[0] == "keep"
            connection.execute("PRAGMA user_version = 0")
        other = ProjectFolderRegistry(desktop_home=home)
        try:
            assert await other.list_creating() == []
        finally:
            await other.close()
    finally:
        await registry.close()


async def test_migration_failure_closes_connection_and_releases_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real SQLite migration error closes its connection and permits a fresh open."""
    from src.desktop.project_folders.registry import ProjectFolderRegistryUnavailable
    import src.desktop.project_folders.registry as registry_module

    home = tmp_path / "desktop"
    home.mkdir()
    path = home / "project-folders.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE project_folders (wrong_column TEXT)")
    original_connect = sqlite3.connect
    opened = []
    def connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        opened.append(connection)
        return connection
    monkeypatch.setattr(registry_module.sqlite3, "connect", connect)
    registry = ProjectFolderRegistry(desktop_home=home)
    try:
        with pytest.raises(ProjectFolderRegistryUnavailable):
            await registry.list_creating()
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            opened[0].execute("SELECT 1")
        with original_connect(path) as connection:
            connection.execute("DROP TABLE project_folders")
        other = ProjectFolderRegistry(desktop_home=home)
        try:
            assert await other.list_creating() == []
        finally:
            await other.close()
    finally:
        await registry.close()

async def test_post_mkdir_unverified_is_never_ready(tmp_path: Path) -> None:
    """An effect that creates a directory but cannot verify it is not reported ready."""
    from src.desktop.project_folders.provisioner import WorkspaceEffectUnverified

    project = tmp_path / "project"
    project.mkdir()
    desktop = tmp_path / "desktop"

    def unverified_maker(target: WorkspaceDirectoryTarget) -> None:
        make_workspace_directory(target)
        raise WorkspaceEffectUnverified()

    service = ProjectFolderService.create(desktop_home=desktop, make_workspace_directory=unverified_maker)
    folder_id = uuid4()
    try:
        await service.create_folder(payload=CreateProjectFolderPayloadDAO(
            request_id=folder_id, kind="workspace", project_home=str(project), name="target"
        ))
        async with asyncio.timeout(3):
            while True:
                result = await service.get_folder(payload=GetProjectFolderPayloadDAO(folder_id=folder_id))
                assert result.folder is not None
                if result.folder.state != "creating":
                    break
                await asyncio.sleep(0.01)
        assert (result.folder.state, result.folder.problem) == ("needs_attention", "effect_unverified")
        assert (desktop / "workspaces" / "project" / "target").is_dir()
    finally:
        await service.close()


async def test_slow_project_home_check_is_bounded_by_the_reserve_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung project-home filesystem never holds the serial request loop past the reserve budget."""
    from src.desktop.project_folders import service as service_module
    from src.desktop.protocol import DesktopRequestError

    project = tmp_path / "project"
    project.mkdir()
    release = threading.Event()

    def hung_inspection(**_: object) -> None:
        release.wait(timeout=5)
        raise AssertionError("the budget should have answered first")

    monkeypatch.setattr(service_module, "PROJECT_FOLDER_RESERVE_BUDGET_SECONDS", 0.1)
    monkeypatch.setattr(service_module.ProjectFolderService, "_inspect_project_home", staticmethod(hung_inspection))
    service = ProjectFolderService.create(desktop_home=tmp_path / "desktop")
    request_id = uuid4()
    try:
        # Open and migrate the registry before the clock starts; that one-time cost is not under test.
        before: ProjectFolderLookupDAO = await service.get_folder(
            payload=GetProjectFolderPayloadDAO(folder_id=request_id)
        )
        assert before.folder is None
        # The guard stays below the 5 s the fake check is held, so only the 0.1 s budget can answer.
        async with asyncio.timeout(4):
            with pytest.raises(DesktopRequestError) as refused:
                await service.create_folder(payload=CreateProjectFolderPayloadDAO(
                    request_id=request_id, kind="workspace", project_home=str(project), name="notes"
                ))
        assert refused.value.error.code == "project_folder_unavailable"
        assert refused.value.error.message == "The project folder did not answer in time. Try again."
        assert (await service.get_folder(payload=GetProjectFolderPayloadDAO(folder_id=request_id))).folder is None
    finally:
        release.set()
        await service.close()
