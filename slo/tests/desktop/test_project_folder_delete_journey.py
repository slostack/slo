"""Project folder preview and delete journeys through the real helper wire protocol.

A real ``slo desktop-helper`` process (launched through tests.desktop.project_folder_helper)
answers ``project_folder_delete_preview`` and ``project_folder_delete`` over pipes, with a real
SQLite registry, real Git repositories and a real per-test ``SLO_HOME`` history root. Nothing is
mocked: running sessions are real lease and participant signals, and worktree effects are checked
with an independent ``git`` call.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from tests.desktop.conftest import (
    desktop_helper_process,
    open_agent_participant,
    register_session_metadata,
)


def git(*, cwd: Path, args: list[str]) -> str:
    """Run Git independently of the helper and return its output."""
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def make_checkout(*, project: Path) -> None:
    """Create a disposable primary Git checkout with one commit."""
    project.mkdir(parents=True)
    git(cwd=project, args=["init", "-q"])
    git(cwd=project, args=["config", "user.name", "Test"])
    git(cwd=project, args=["config", "user.email", "test@example.com"])
    (project / "file").write_text("original", encoding="utf-8")
    git(cwd=project, args=["add", "file"])
    git(cwd=project, args=["commit", "-qm", "initial"])


def helper_argv(*, desktop: Path) -> tuple[str, ...]:
    """Return the argv of one test helper over the given desktop home."""
    return (
        sys.executable,
        "-m",
        "tests.desktop.project_folder_helper",
        "--desktop-home",
        str(desktop),
    )


async def create_ready_folder(helper, *, folder_id: str, kind: str, project: Path, name: str) -> dict:
    """Create one folder through the wire and wait until it is ready, returning its body."""
    payload = {"request_id": folder_id, "kind": kind, "project_home": str(project), "name": name}
    created = await helper.request(operation="project_folder_create", payload=payload)
    assert created["payload"]["state"] == "creating", created
    async with asyncio.timeout(10):
        while True:
            result = await helper.request(operation="project_folder_get", payload={"folder_id": folder_id})
            folder = result["payload"]["folder"]
            if folder["state"] != "creating":
                break
            await asyncio.sleep(0.02)
    assert folder["state"] == "ready", folder
    return folder


async def test_workspace_preview_and_delete_with_sessions(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
) -> None:
    """Preview shows a workspace's sessions and null Git fields; delete removes tree, row and history."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    desktop: Path = tmp_path / "desktop"
    folder_id: str = str(uuid4())
    inside_id: str = str(uuid4())
    nested_id: str = str(uuid4())
    outside_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        folder = await create_ready_folder(
            helper, folder_id=folder_id, kind="workspace", project=project, name="Notes"
        )
        folder_path: Path = Path(folder["folder_path"])
        await register_session_metadata(
            history_store=session_history_store, session_id=inside_id, workdir=folder_path
        )
        await register_session_metadata(
            history_store=session_history_store, session_id=nested_id, workdir=folder_path / "sub"
        )
        await register_session_metadata(
            history_store=session_history_store, session_id=outside_id, workdir=project
        )

        preview = await helper.request(
            operation="project_folder_delete_preview", payload={"folder_id": folder_id}
        )

        assert preview["outcome"] == "ok", preview
        body = preview["payload"]
        assert body["folder_id"] == folder_id
        assert body["kind"] == "workspace"
        assert body["name"] == "Notes"
        assert body["folder_path"] == str(folder_path)
        assert body["branch"] is None
        assert body["uncommitted_changes"] is None
        assert sorted(body["session_ids"]) == sorted([inside_id, nested_id])
        assert body["running_session_ids"] == []

        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": True},
        )

        assert deleted["outcome"] == "ok", deleted
        assert deleted["payload"]["folder_id"] == folder_id
        assert sorted(deleted["payload"]["deleted_session_ids"]) == sorted([inside_id, nested_id])
        assert not folder_path.exists()
        assert not (session_history_store.root / inside_id).exists()
        assert not (session_history_store.root / nested_id).exists()
        assert (session_history_store.root / outside_id / "session.json").is_file()
        lookup = await helper.request(operation="project_folder_get", payload={"folder_id": folder_id})
        assert lookup["payload"]["folder"] is None
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_preview_ignores_a_session_whose_workdir_is_a_symlink_loop(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
) -> None:
    """A session workdir that cannot be resolved is not in the folder and does not break the preview."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    desktop: Path = tmp_path / "desktop"
    folder_id: str = str(uuid4())
    inside_id: str = str(uuid4())
    looped_id: str = str(uuid4())
    looped: Path = tmp_path / "looped"
    looped.symlink_to(looped)
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "loop.stderr"
    ) as helper:
        folder = await create_ready_folder(
            helper, folder_id=folder_id, kind="workspace", project=project, name="Notes"
        )
        await register_session_metadata(
            history_store=session_history_store, session_id=inside_id, workdir=Path(folder["folder_path"])
        )
        await register_session_metadata(
            history_store=session_history_store, session_id=looped_id, workdir=looped
        )

        preview = await helper.request(
            operation="project_folder_delete_preview", payload={"folder_id": folder_id}
        )

        assert preview["outcome"] == "ok", preview
        assert preview["payload"]["session_ids"] == [inside_id]
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_worktree_preview_counts_uncommitted_changes_and_delete_keeps_the_branch(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
) -> None:
    """A worktree previews its branch and change count; delete unregisters it and keeps the branch."""
    project: Path = tmp_path / "atlas"
    make_checkout(project=project)
    desktop: Path = tmp_path / "desktop"
    folder_id: str = str(uuid4())
    session_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        folder = await create_ready_folder(
            helper, folder_id=folder_id, kind="worktree", project=project, name="chart-legend"
        )
        target: Path = Path(folder["folder_path"])
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=target
        )
        (target / "file").write_text("changed", encoding="utf-8")
        (target / "new.txt").write_text("untracked", encoding="utf-8")

        preview = await helper.request(
            operation="project_folder_delete_preview", payload={"folder_id": folder_id}
        )

        assert preview["outcome"] == "ok", preview
        body = preview["payload"]
        assert body["kind"] == "worktree"
        assert body["branch"] == "slo/chart-legend"
        assert body["uncommitted_changes"] == 2
        assert body["session_ids"] == [session_id]
        assert body["running_session_ids"] == []

        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": False},
        )

        assert deleted["outcome"] == "ok", deleted
        assert deleted["payload"] == {"folder_id": folder_id, "deleted_session_ids": []}
        assert not target.exists()
        assert str(target) not in git(cwd=project, args=["worktree", "list", "--porcelain"])
        assert git(cwd=project, args=["branch", "--list", "slo/chart-legend"]) == "slo/chart-legend"
        assert (session_history_store.root / session_id / "session.json").is_file()
        lookup = await helper.request(operation="project_folder_get", payload={"folder_id": folder_id})
        assert lookup["payload"]["folder"] is None
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_delete_refuses_while_a_folder_session_is_running(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    channel_gateway: ChannelGateway,
) -> None:
    """A folder with a headless (running) session keeps its tree, row and history."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    desktop: Path = tmp_path / "desktop"
    folder_id: str = str(uuid4())
    running_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        folder = await create_ready_folder(
            helper, folder_id=folder_id, kind="workspace", project=project, name="Notes"
        )
        folder_path: Path = Path(folder["folder_path"])
        await register_session_metadata(
            history_store=session_history_store, session_id=running_id, workdir=folder_path
        )
        await open_agent_participant(gateway=channel_gateway, session_id=running_id)

        preview = await helper.request(
            operation="project_folder_delete_preview", payload={"folder_id": folder_id}
        )
        assert preview["payload"]["running_session_ids"] == [running_id]

        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": True},
        )

        assert deleted["outcome"] == "error"
        assert deleted["error"]["code"] == "session_is_running", deleted
        assert folder_path.is_dir()
        assert (session_history_store.root / running_id / "session.json").is_file()
        lookup = await helper.request(operation="project_folder_get", payload={"folder_id": folder_id})
        assert lookup["payload"]["folder"]["state"] == "ready"
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_delete_of_an_unknown_folder_is_project_folder_not_found(
    tmp_path: Path,
) -> None:
    """Preview and delete of an unknown id are refused without touching anything."""
    desktop: Path = tmp_path / "desktop"
    unknown_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        preview = await helper.request(
            operation="project_folder_delete_preview", payload={"folder_id": unknown_id}
        )
        assert preview["outcome"] == "error"
        assert preview["error"]["code"] == "project_folder_not_found", preview
        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": unknown_id, "delete_sessions": False},
        )
        assert deleted["outcome"] == "error"
        assert deleted["error"]["code"] == "project_folder_not_found", deleted
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_delete_refuses_a_creating_folder_as_busy(
    tmp_path: Path,
) -> None:
    """A folder still in the provisioning lane cannot be deleted."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    desktop: Path = tmp_path / "desktop"
    gate: Path = tmp_path / "gate"
    folder_id: str = str(uuid4())
    argv = (
        sys.executable,
        "-m",
        "tests.desktop.project_folder_helper",
        "--desktop-home",
        str(desktop),
        "--gate-file",
        str(gate),
    )
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "h.stderr") as helper:
        created = await helper.request(
            operation="project_folder_create",
            payload={
                "request_id": folder_id,
                "kind": "workspace",
                "project_home": str(project),
                "name": "Gated",
            },
        )
        assert created["payload"]["state"] == "creating", created

        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": False},
        )

        assert deleted["outcome"] == "error"
        assert deleted["error"]["code"] == "project_folder_busy", deleted
        lookup = await helper.request(operation="project_folder_get", payload={"folder_id": folder_id})
        assert lookup["payload"]["folder"]["state"] == "creating"
        gate.touch()
        async with asyncio.timeout(10):
            while True:
                lookup = await helper.request(
                    operation="project_folder_get", payload={"folder_id": folder_id}
                )
                if lookup["payload"]["folder"]["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_delete_refuses_a_folder_path_escaping_through_a_symlink(
    tmp_path: Path,
) -> None:
    """A registry row whose path escapes the desktop home through a symlink is refused, not deleted."""
    import sqlite3
    from datetime import datetime, timezone

    project: Path = tmp_path / "atlas"
    project.mkdir()
    desktop: Path = tmp_path / "desktop"
    outside: Path = tmp_path / "outside"
    (outside / "atlas").mkdir(parents=True)
    keep: Path = outside / "atlas" / "Escape"
    keep.mkdir()
    (keep / "keep.txt").write_text("untouched", encoding="utf-8")
    folder_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        # Force the registry open so its file and schema exist, then close the helper to release the lock.
        listing = await helper.request(operation="project_folder_list")
        assert listing["outcome"] == "ok", listing
        helper.close_stdin()
        assert await helper.wait() == 0
    with sqlite3.connect(desktop / "project-folders.db") as connection:
        connection.execute(
            "INSERT INTO project_folders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                folder_id,
                "workspace",
                "Escape",
                str(project.resolve()),
                str(project),
                str(keep),
                str(keep).casefold(),
                datetime.now(timezone.utc).isoformat(),
                "ready",
                None,
                None,
                None,
            ),
        )
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h2.stderr"
    ) as helper:
        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": False},
        )
        assert deleted["outcome"] == "error"
        assert deleted["error"]["code"] == "project_folder_unavailable", deleted
        preview = await helper.request(
            operation="project_folder_delete_preview", payload={"folder_id": folder_id}
        )
        assert preview["outcome"] == "error"
        assert preview["error"]["code"] == "project_folder_unavailable", preview
        helper.close_stdin()
        assert await helper.wait() == 0
    assert (keep / "keep.txt").read_text(encoding="utf-8") == "untouched"


async def test_delete_refuses_a_folder_path_hidden_behind_a_parent_symlink(
    tmp_path: Path,
) -> None:
    """A planted symlink at a managed parent makes the recorded path a refusal, and the target survives."""
    import sqlite3
    from datetime import datetime, timezone

    project: Path = tmp_path / "atlas"
    project.mkdir()
    desktop: Path = tmp_path / "desktop"
    outside: Path = tmp_path / "outside"
    (outside / "Linked").mkdir(parents=True)
    (outside / "Linked" / "keep.txt").write_text("untouched", encoding="utf-8")
    folder_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        listing = await helper.request(operation="project_folder_list")
        assert listing["outcome"] == "ok", listing
        helper.close_stdin()
        assert await helper.wait() == 0
    link: Path = desktop / "workspaces" / "atlas"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)
    folder_path: Path = desktop / "workspaces" / "atlas" / "Linked"
    with sqlite3.connect(desktop / "project-folders.db") as connection:
        connection.execute(
            "INSERT INTO project_folders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                folder_id,
                "workspace",
                "Linked",
                str(project.resolve()),
                str(project),
                str(folder_path),
                str(folder_path).casefold(),
                datetime.now(timezone.utc).isoformat(),
                "ready",
                None,
                None,
                None,
            ),
        )
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h2.stderr"
    ) as helper:
        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": False},
        )
        assert deleted["outcome"] == "error"
        assert deleted["error"]["code"] == "project_folder_unavailable", deleted
        helper.close_stdin()
        assert await helper.wait() == 0
    assert (outside / "Linked" / "keep.txt").read_text(encoding="utf-8") == "untouched"
    assert link.is_symlink()


async def test_workspace_delete_never_follows_a_symlink_inside_the_tree(
    tmp_path: Path,
) -> None:
    """A symlink planted inside a workspace is unlinked; the outside target it names survives."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    desktop: Path = tmp_path / "desktop"
    outside: Path = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("untouched", encoding="utf-8")
    folder_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        folder = await create_ready_folder(
            helper, folder_id=folder_id, kind="workspace", project=project, name="Notes"
        )
        folder_path: Path = Path(folder["folder_path"])
        (folder_path / "link-out").symlink_to(outside, target_is_directory=True)

        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": False},
        )

        assert deleted["outcome"] == "ok", deleted
        assert not folder_path.exists()
        assert not folder_path.is_symlink()
        helper.close_stdin()
        assert await helper.wait() == 0
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "untouched"


async def register_folder_row(
    *,
    tmp_path: Path,
    desktop: Path,
    kind: str,
    name: str,
    project: Path,
    folder_path: Path,
    branch: str | None,
    base_commit: str | None,
) -> str:
    """Create the registry through a real helper, then record one ready row whose path the test chose."""
    import sqlite3
    from datetime import datetime, timezone

    folder_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h0.stderr"
    ) as helper:
        listing = await helper.request(operation="project_folder_list")
        assert listing["outcome"] == "ok", listing
        helper.close_stdin()
        assert await helper.wait() == 0
    with sqlite3.connect(desktop / "project-folders.db") as connection:
        connection.execute(
            "INSERT INTO project_folders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                folder_id,
                kind,
                name,
                str(project.resolve()),
                str(project),
                str(folder_path),
                str(folder_path).casefold(),
                datetime.now(timezone.utc).isoformat(),
                "ready",
                None,
                branch,
                base_commit,
            ),
        )
    return folder_id


async def test_delete_refuses_a_worktree_row_outside_the_desktop_worktrees_root(
    tmp_path: Path,
) -> None:
    """A worktree row naming a registered worktree outside <desktop home>/worktrees is refused; Git keeps it."""
    project: Path = tmp_path / "atlas"
    make_checkout(project=project)
    desktop: Path = tmp_path / "desktop"
    user_worktree: Path = tmp_path / "user-worktree"
    git(cwd=project, args=["worktree", "add", "-q", "-b", "user/own", str(user_worktree)])
    (user_worktree / "work.txt").write_text("precious", encoding="utf-8")
    folder_id: str = await register_folder_row(
        tmp_path=tmp_path,
        desktop=desktop,
        kind="worktree",
        name="user-worktree",
        project=project,
        folder_path=user_worktree,
        branch="user/own",
        base_commit=git(cwd=project, args=["rev-parse", "HEAD"]),
    )
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        preview = await helper.request(
            operation="project_folder_delete_preview", payload={"folder_id": folder_id}
        )
        assert preview["outcome"] == "error"
        assert preview["error"]["code"] == "project_folder_unavailable", preview
        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": False},
        )
        assert deleted["outcome"] == "error"
        assert deleted["error"]["code"] == "project_folder_unavailable", deleted
        helper.close_stdin()
        assert await helper.wait() == 0
    assert (user_worktree / "work.txt").read_text(encoding="utf-8") == "precious"
    assert str(user_worktree.resolve()) in git(cwd=project, args=["worktree", "list", "--porcelain"])


async def test_delete_refuses_a_workspace_row_naming_the_project_workspaces_root(
    tmp_path: Path,
) -> None:
    """A workspace row whose path is <desktop home>/workspaces/<project> itself would delete siblings; refused."""
    project: Path = tmp_path / "atlas"
    project.mkdir()
    desktop: Path = tmp_path / "desktop"
    managed_root: Path = desktop / "workspaces" / "atlas"
    sibling: Path = managed_root / "Sibling"
    folder_id: str = await register_folder_row(
        tmp_path=tmp_path,
        desktop=desktop,
        kind="workspace",
        name="atlas",
        project=project,
        folder_path=managed_root,
        branch=None,
        base_commit=None,
    )
    sibling.mkdir(parents=True)
    (sibling / "keep.txt").write_text("untouched", encoding="utf-8")
    async with desktop_helper_process(
        argv=helper_argv(desktop=desktop), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": False},
        )
        assert deleted["outcome"] == "error"
        assert deleted["error"]["code"] == "project_folder_unavailable", deleted
        helper.close_stdin()
        assert await helper.wait() == 0
    assert (sibling / "keep.txt").read_text(encoding="utf-8") == "untouched"


async def test_folder_preview_and_delete_include_sidebar_descendant(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
) -> None:
    """A sidebar under a folder session is previewed and deleted with its parent."""
    from src.agents.slo_agent.history.dao import SidebarSessionDAO

    project: Path = tmp_path / "atlas"
    project.mkdir()
    folder_id: str = str(uuid4())
    parent_id: str = str(uuid4())
    sidebar_id: str = str(uuid4())
    async with desktop_helper_process(
        argv=helper_argv(desktop=tmp_path / "desktop"), stderr_path=tmp_path / "h.stderr"
    ) as helper:
        folder = await create_ready_folder(
            helper, folder_id=folder_id, kind="workspace", project=project, name="Notes"
        )
        folder_path: Path = Path(folder["folder_path"])
        await register_session_metadata(
            history_store=session_history_store, session_id=parent_id, workdir=folder_path
        )
        await session_history_store.ensure_session(
            session_id=sidebar_id,
            workdir=folder_path,
            model_name="model-x",
            parent_session_id=parent_id,
            session_role="sub_agent",
            sidebar=SidebarSessionDAO(sidebar_subject="why", reasoning_level="medium"),
        )

        preview = await helper.request(
            operation="project_folder_delete_preview", payload={"folder_id": folder_id}
        )
        assert preview["outcome"] == "ok", preview
        assert sorted(preview["payload"]["session_ids"]) == sorted([parent_id, sidebar_id])

        deleted = await helper.request(
            operation="project_folder_delete",
            payload={"folder_id": folder_id, "delete_sessions": True},
        )
        assert deleted["outcome"] == "ok", deleted
        assert set(deleted["payload"]["deleted_session_ids"]) == {parent_id, sidebar_id}
        assert not (session_history_store.root / sidebar_id).exists()
        helper.close_stdin()
        assert await helper.wait() == 0
