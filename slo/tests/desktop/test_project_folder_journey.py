"""Project folder journeys through a real helper and disposable SQLite registry."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from tests.desktop.conftest import desktop_helper_process, register_session_metadata


async def test_workspace_is_reserved_then_ready_outside_the_project_home(tmp_path: Path) -> None:
    """Reserve, provision, replay and read back a workspace without changing its project."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    (project / "notes.txt").write_bytes(b"original contents\n")
    desktop_home: Path = tmp_path / "desktop"
    gate: Path = tmp_path / "gate"
    folder_id: str = str(uuid4())
    payload: dict[str, str] = {
        "request_id": folder_id,
        "kind": "workspace",
        "project_home": str(project),
        "name": "Launch notes",
    }
    argv: tuple[str, ...] = (
        sys.executable,
        "-m",
        "tests.desktop.project_folder_helper",
        "--desktop-home",
        str(desktop_home),
        "--gate-file",
        str(gate),
    )
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "helper.stderr") as helper:
        reply = await helper.request(operation="project_folder_create", payload=payload)
        assert reply["outcome"] == "ok", reply
        assert reply["payload"]["state"] == "creating"
        assert not (desktop_home / "workspaces" / "atlas" / "Launch notes").exists()
        gate.touch()
        async with asyncio.timeout(10):
            while True:
                response = await helper.request(
                    operation="project_folder_get", payload={"folder_id": folder_id}
                )
                folder = response["payload"]["folder"]
                if folder["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert folder["state"] == "ready"
        assert folder["folder_path"] == str(desktop_home.resolve() / "workspaces" / "atlas" / "Launch notes")
        assert Path(folder["folder_path"]).is_dir()
        assert Path(folder["folder_path"]).stat().st_uid == os.getuid()
        replay = await helper.request(operation="project_folder_create", payload=payload)
        assert replay["payload"] == folder
        helper.close_stdin()
        assert await helper.wait() == 0
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "helper-restart.stderr") as helper:
        listing = await helper.request(operation="project_folder_list")
        assert listing["payload"]["folders"] == [folder]
        replay = await helper.request(operation="project_folder_create", payload=payload)
        assert replay["payload"] == folder
        helper.close_stdin()
        assert await helper.wait() == 0
    assert sorted(path.name for path in project.iterdir()) == ["notes.txt"]
    assert (project / "notes.txt").read_bytes() == b"original contents\n"


async def test_workspace_names_and_collisions(tmp_path: Path) -> None:
    """Validate segments and reject occupied destinations without adopting or writing them."""
    import sqlite3

    project = tmp_path / "a" / "atlas"
    other = tmp_path / "b" / "atlas"
    project.mkdir(parents=True)
    other.mkdir(parents=True)
    desktop = tmp_path / "desktop"
    occupied = desktop / "workspaces" / "atlas" / "Occupied"
    occupied.mkdir(parents=True)
    (occupied / "keep").write_text("untouched", encoding="utf-8")
    broken = occupied.parent / "Broken"
    broken.symlink_to(tmp_path / "missing")
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "names.stderr") as helper:

        async def create(*, name: str, home: Path = project) -> dict:
            return await helper.request(
                operation="project_folder_create",
                payload={
                    "request_id": str(uuid4()),
                    "kind": "workspace",
                    "project_home": str(home),
                    "name": name,
                },
            )

        valid = await create(name="  Launch   notes  ")
        assert valid["outcome"] == "ok", valid
        assert valid["payload"]["name"] == "Launch notes"
        for name in (
            "",
            ".",
            "..",
            ".hidden",
            "ends.",
            "a/b",
            "a\\b",
            "a:b",
            "a*",
            "a?",
            'a"',
            "a<",
            "a>",
            "a|",
            "a\x00b",
            "x" * 81,
        ):
            result = await create(name=name)
            assert result["error"]["code"] == "invalid_request", (name, result)
        for name, home in (
            ("launch notes", project),
            ("Launch notes", other),
            ("Occupied", project),
            ("Broken", project),
        ):
            result = await create(name=name, home=home)
            assert result["error"]["code"] == "project_folder_conflict", (name, result)
        helper.close_stdin()
        assert await helper.wait() == 0
    with sqlite3.connect(desktop / "project-folders.db") as connection:
        assert connection.execute("SELECT name FROM project_folders").fetchall() == [("Launch notes",)]
    assert (occupied / "keep").read_text(encoding="utf-8") == "untouched"
    assert broken.is_symlink()
    assert list(project.iterdir()) == [] and list(other.iterdir()) == []


async def test_replay_busy_kind_and_restart_recovery(tmp_path: Path) -> None:
    """Replay terminal results, enforce lane capacity and classify interrupted effects."""
    import sqlite3

    project = tmp_path / "atlas"
    project.mkdir()
    desktop = tmp_path / "desktop"
    gate = tmp_path / "gate"
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop),
            "--lane-capacity", "1", "--gate-file", str(gate))
    first = {"request_id": str(uuid4()), "kind": "workspace", "project_home": str(project), "name": "First"}
    second = {**first, "request_id": str(uuid4()), "name": "Second"}
    worktree = {**first, "request_id": str(uuid4()), "kind": "worktree", "name": "feature"}
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "a3.stderr") as helper:
        assert (await helper.request(operation="project_folder_create", payload=first))["payload"]["state"] == "creating"
        changed = await helper.request(operation="project_folder_create", payload={**first, "name": "Changed"})
        assert changed["error"]["code"] == "idempotency_conflict"
        busy = await helper.request(operation="project_folder_create", payload=second)
        assert busy["error"]["code"] == "project_folder_busy"
        refused = await helper.request(operation="project_folder_create", payload=worktree)
        assert refused["error"]["code"] == "project_folder_busy"
        helper.close_stdin()
        assert await helper.wait() == 0
    with sqlite3.connect(desktop / "project-folders.db") as db:
        assert db.execute("SELECT folder_id FROM project_folders").fetchall() == [(first["request_id"],)]
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "a3-restart.stderr") as helper:
        async with asyncio.timeout(10):
            while True:
                result = await helper.request(operation="project_folder_get", payload={"folder_id": first["request_id"]})
                failed = result["payload"]["folder"]
                if failed["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert (failed["state"], failed["problem"]) == ("failed", "helper_restarted")
        assert (await helper.request(operation="project_folder_create", payload=first))["payload"] == failed
        assert (await helper.request(operation="project_folder_create", payload=second))["payload"]["state"] == "creating"
        helper.close_stdin()
        assert await helper.wait() == 0
    destination = desktop / "workspaces" / "atlas" / "Second"
    destination.mkdir(parents=True)
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "a3-present.stderr") as helper:
        async with asyncio.timeout(10):
            while True:
                result = await helper.request(operation="project_folder_get", payload={"folder_id": second["request_id"]})
                recovered = result["payload"]["folder"]
                if recovered["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert (recovered["state"], recovered["problem"]) == ("needs_attention", "helper_restarted")
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_desktop_home_is_resolved_before_folder_paths(
    tmp_path: Path, session_history_store: FilesystemSessionHistoryStore
) -> None:
    """Resolve parent links, but refuse a link at the desktop-home boundary."""
    project = tmp_path / "atlas"
    project.mkdir()
    real_parent = tmp_path / "real"
    real_parent.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real_parent, target_is_directory=True)
    desktop = alias / "desktop"
    payload = {"request_id": str(uuid4()), "kind": "workspace", "project_home": str(project), "name": "Notes"}
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "real.stderr") as helper:
        reply = await helper.request(operation="project_folder_create", payload=payload)
        folder_path = reply["payload"]["folder_path"]
        assert folder_path == str(real_parent.resolve() / "desktop" / "workspaces" / "atlas" / "Notes")
        async with asyncio.timeout(10):
            while True:
                result = await helper.request(operation="project_folder_get", payload={"folder_id": payload["request_id"]})
                if result["payload"]["folder"]["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert result["payload"]["folder"]["state"] == "ready"
        session_id = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=Path(folder_path)
        )
        listing = await helper.request(operation="list_sessions")
        assert listing["outcome"] == "ok"
        session = next(item for item in listing["payload"]["sessions"] if item["session_id"] == session_id)
        assert session["project_path"] == folder_path
        helper.close_stdin()
        assert await helper.wait() == 0
    link = tmp_path / "desktop-link"
    link.symlink_to(real_parent / "desktop", target_is_directory=True)
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(link))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "link.stderr") as helper:
        result = await helper.request(operation="project_folder_list")
        assert result["error"]["code"] == "project_folder_unavailable"
        assert result["error"]["message"] == "Project folders are unavailable on this node."
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_lock_deadline_and_concurrent_registry_use(tmp_path: Path) -> None:
    """A locked registry refuses another helper; a gated effect never blocks reads."""
    project = tmp_path / "atlas"
    project.mkdir()
    desktop = tmp_path / "desktop"
    gate = tmp_path / "gate"
    base = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop),
            "--workspace-deadline", "4", "--gate-file", str(gate))
    owner_argv = ("/usr/bin/env", f"SLO_HOME={tmp_path / 'owner'}", *base)
    contender_argv = ("/usr/bin/env", f"SLO_HOME={tmp_path / 'contender'}", *base)
    payload = {"request_id": str(uuid4()), "kind": "workspace", "project_home": str(project), "name": "Notes"}
    async with desktop_helper_process(argv=owner_argv, stderr_path=tmp_path / "a4-owner.stderr") as owner:
        created = await owner.request(operation="project_folder_create", payload=payload)
        assert created["payload"]["state"] == "creating"
        lookup = await owner.request(operation="project_folder_get", payload={"folder_id": payload["request_id"]})
        listing = await owner.request(operation="project_folder_list")
        assert lookup["payload"]["folder"]["state"] == "creating"
        assert listing["payload"]["folders"][0]["state"] == "creating"
        assert not gate.exists()
        async with desktop_helper_process(argv=contender_argv, stderr_path=tmp_path / "a4-contender.stderr") as contender:
            locked = await contender.request(operation="project_folder_list")
            assert locked["error"]["code"] == "project_folder_unavailable"
            assert locked["error"]["message"] == "Another Slo helper on this node is using project folders."
            contender.close_stdin()
            assert await contender.wait() == 0
        gate.touch()
        owner.close_stdin()
        assert await owner.wait() == 0
    gate.unlink()
    deadline_argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop),
                     "--workspace-deadline", "0.1", "--gate-file", str(gate))
    payload = {**payload, "request_id": str(uuid4()), "name": "Deadline"}
    async with desktop_helper_process(argv=deadline_argv, stderr_path=tmp_path / "a4-deadline.stderr") as owner:
        assert (await owner.request(operation="project_folder_create", payload=payload))["payload"]["state"] == "creating"
        async with asyncio.timeout(3):
            while True:
                lookup = await owner.request(operation="project_folder_get", payload={"folder_id": payload["request_id"]})
                listing = await owner.request(operation="project_folder_list")
                assert listing["outcome"] == "ok"
                folder = lookup["payload"]["folder"]
                if folder["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert (folder["state"], folder["problem"]) == ("needs_attention", "deadline_exceeded")
        owner.close_stdin()
        assert await owner.wait() == 0
