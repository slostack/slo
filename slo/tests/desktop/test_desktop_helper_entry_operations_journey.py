"""07.a.1 entry operations through the real helper's JSON lines and a disposable git worktree."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from tests.desktop.conftest import DesktopHelperProcess, JsonFrame, register_session_metadata


@pytest.fixture(autouse=True)
def isolated_trash(*, isolated_slo_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Set HOME and XDG_DATA_HOME before the helper inherits the test environment."""
    home = isolated_slo_home / "home"
    data = isolated_slo_home / "data"
    home.mkdir(exist_ok=True)
    data.mkdir()
    monkeypatch.setenv(name="HOME", value=str(home))
    monkeypatch.setenv(name="XDG_DATA_HOME", value=str(data))
    if sys.platform == "darwin":
        trash = home / ".Trash"
        trash.mkdir()
        return trash
    trash = data / "Trash"
    trash.mkdir()
    return trash / "files"


@pytest.fixture
async def git_worktree(
    *, tmp_path: Path, session_history_store: FilesystemSessionHistoryStore
) -> tuple[Path, str]:
    """Commit a seed file and register the git worktree as the session's workdir."""
    root = tmp_path.resolve() / "worktree"
    root.mkdir()
    (root / "taken.md").write_bytes(b"original\n")
    for args in (["init", "-q"], ["add", "taken.md"], ["commit", "-qm", "initial"]):
        subprocess.run(
            args=[
                "git",
                "-c",
                "user.email=slo@example.com",
                "-c",
                "user.name=Slo",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=root,
            check=True,
            capture_output=True,
        )
    session_id = str(uuid4())
    await register_session_metadata(history_store=session_history_store, session_id=session_id, workdir=root)
    return root, session_id


def ok_payload(*, reply: JsonFrame) -> JsonFrame:
    """Assert wire success before accessing the operation payload, showing any refusal."""
    assert reply["outcome"] == "ok", reply
    return reply["payload"]


class TestEntryOperationsOverPipes:
    """Exercise every entry mutation against a real node worktree (1·A8)."""

    async def test_1_a8_create_rename_and_delete_without_overwriting(
        self, *, desktop_helper: DesktopHelperProcess, git_worktree: tuple[Path, str], isolated_trash: Path
    ) -> None:
        """1·A8: Create and rename a root file, move it to Trash, and remove a populated folder."""
        root, session_id = git_worktree
        session = {"session_id": session_id}
        create = {**session, "path": "guide.md", "content": "", "encoding": "utf-8"}
        made = ok_payload(
            reply=await desktop_helper.request(operation="workspace_create_file", payload=create)
        )
        assert made["path"] == "guide.md"
        assert made["version"]["size_bytes"] == 0
        assert (root / "guide.md").read_bytes() == b""
        (root / "guide.md").write_bytes(b"guide\n")

        duplicate = await desktop_helper.request(operation="workspace_create_file", payload=create)
        assert (duplicate.get("error") or {}).get("code") == "file_exists", duplicate
        refused = await desktop_helper.request(
            operation="workspace_rename", payload={**session, "path": "guide.md", "new_path": "taken.md"}
        )
        assert (refused.get("error") or {}).get("code") == "file_exists", refused
        assert (root / "guide.md").read_bytes() == b"guide\n"
        assert (root / "taken.md").read_bytes() == b"original\n"

        renamed = ok_payload(
            reply=await desktop_helper.request(
                operation="workspace_rename", payload={**session, "path": "guide.md", "new_path": "howto.md"}
            )
        )
        assert renamed == {
            "path": "guide.md",
            "new_path": "howto.md",
            "outcome": "renamed",
            "recovery_path": None,
        }
        assert not (root / "guide.md").exists()
        assert (root / "howto.md").read_bytes() == b"guide\n"
        trashed = ok_payload(
            reply=await desktop_helper.request(
                operation="workspace_delete", payload={**session, "path": "howto.md", "disposal": "trash"}
            )
        )
        assert trashed == {"path": "howto.md", "disposal": "trash"}
        assert not (root / "howto.md").exists()
        assert (isolated_trash / "howto.md").read_bytes() == b"guide\n"

        folder = ok_payload(
            reply=await desktop_helper.request(
                operation="workspace_create_folder", payload={**session, "path": "build"}
            )
        )
        assert folder == {"path": "build"}
        assert (root / "build").is_dir()
        (root / "build" / "cache.txt").write_bytes(b"cache\n")
        (root / "shortcut").symlink_to(root / "build", target_is_directory=True)
        link_delete = ok_payload(
            reply=await desktop_helper.request(
                operation="workspace_delete", payload={**session, "path": "shortcut", "disposal": "permanent"}
            )
        )
        assert link_delete == {"path": "shortcut", "disposal": "permanent"}
        assert not (root / "shortcut").is_symlink()
        assert (root / "build" / "cache.txt").read_bytes() == b"cache\n"
        deleted = ok_payload(
            reply=await desktop_helper.request(
                operation="workspace_delete", payload={**session, "path": "build", "disposal": "permanent"}
            )
        )
        assert deleted == {"path": "build", "disposal": "permanent"}
        assert not (root / "build").exists()
        deadline = time.monotonic() + 5
        listed = ok_payload(
            reply=await desktop_helper.request(
                operation="workspace_list", payload={**session, "directory": ""}
            )
        )
        assert [entry["name"] for entry in listed["entries"]] == ["taken.md"]
        while list(root.glob(".slo-delete-*")) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert not list(root.glob(".slo-delete-*"))

        write = {
            **session,
            "path": "legacy.md",
            "content_base64": "bGVnYWN5Cg==",
            "precondition": "must_not_exist",
        }
        assert (
            ok_payload(reply=await desktop_helper.request(operation="workspace_write", payload=write))["path"]
            == "legacy.md"
        )
        old_refusal = await desktop_helper.request(
            operation="workspace_write", payload={**write, "content_base64": "bmV3Cg=="}
        )
        assert (old_refusal.get("error") or {}).get("code") == "file_changed", old_refusal
        assert (root / "legacy.md").read_bytes() == b"legacy\n"
        assert not list(root.rglob(".slo-save-*"))


async def test_1_a28_absolute_links_are_entries_not_targets(
    *, desktop_helper: DesktopHelperProcess, git_worktree: tuple[Path, str]
) -> None:
    """1·A28: Absolute request paths rename/unlink a link itself; Trash refuses it."""
    root, session_id = git_worktree
    session = {"session_id": session_id}
    target = root / "taken.md"
    link = root / "alias.md"
    moved = root / "moved.md"
    link.symlink_to(target)
    renamed = ok_payload(
        reply=await desktop_helper.request(
            operation="workspace_rename", payload={**session, "path": str(link), "new_path": str(moved)}
        )
    )
    assert renamed == {
        "path": "alias.md",
        "new_path": "moved.md",
        "outcome": "renamed",
        "recovery_path": None,
    }
    assert not link.is_symlink()
    assert moved.readlink() == target
    assert target.read_bytes() == b"original\n"

    request = {**session, "path": str(moved)}
    refused = await desktop_helper.request(
        operation="workspace_delete", payload={**request, "disposal": "trash"}
    )
    assert (refused.get("error") or {}).get("code") == "trash_unavailable", refused
    assert moved.readlink() == target
    deleted = ok_payload(
        reply=await desktop_helper.request(
            operation="workspace_delete", payload={**request, "disposal": "permanent"}
        )
    )
    assert deleted == {"path": "moved.md", "disposal": "permanent"}
    assert not moved.is_symlink()
    assert target.read_bytes() == b"original\n"

    dangling = root / "dangling.md"
    dangling.symlink_to(root / "absent.md")
    deleted_dangling = ok_payload(
        reply=await desktop_helper.request(
            operation="workspace_delete", payload={**session, "path": str(dangling), "disposal": "permanent"}
        )
    )
    assert deleted_dangling == {"path": "dangling.md", "disposal": "permanent"}
    assert not dangling.is_symlink()
    assert not (root / "absent.md").exists()


class TestEntryRefusals:
    async def test_1_a9_bad_paths_leave_the_tree_unchanged(
        self, *, desktop_helper: DesktopHelperProcess, git_worktree: tuple[Path, str]
    ) -> None:
        """Reject written traversal, the root and Git paths in rule order."""
        root, session_id = git_worktree
        alias = root.parent / "alias"
        alias.symlink_to(root.parent)
        (root / "docs").mkdir()
        snapshot = sorted(root.rglob("*"))
        for path, code in (
            ("../new", "path_outside_worktree"),
            (f"{root}/../worktree/.git", "path_outside_worktree"),
            (str(alias / root.name), "path_invalid"),
            (".git", "path_invalid"),
            (".GIT/new", "path_invalid"),
        ):
            reply = await desktop_helper.request(
                operation="workspace_create_folder", payload={"session_id": session_id, "path": path}
            )
            assert (reply.get("error") or {}).get("code") == code, reply
        reply = await desktop_helper.request(
            operation="workspace_rename",
            payload={"session_id": session_id, "path": "docs", "new_path": "docs/child"},
        )
        assert (reply.get("error") or {}).get("code") == "path_invalid", reply
        if (root / "DOCS").is_dir():
            reply = await desktop_helper.request(
                operation="workspace_rename",
                payload={"session_id": session_id, "path": "docs", "new_path": "DOCS/child"},
            )
            assert (reply.get("error") or {}).get("code") == "path_invalid", reply
        assert sorted(root.rglob("*")) == snapshot
        assert (root / "taken.md").read_bytes() == b"original\n"


async def test_1_a10_trash_is_one_rename_into_the_home_trash(
    *, desktop_helper: DesktopHelperProcess, git_worktree: tuple[Path, str], isolated_trash: Path
) -> None:
    """Missing Trash never triggers a delete; collisions preserve both files."""
    root, session_id = git_worktree
    trash_root = isolated_trash if sys.platform == "darwin" else isolated_trash.parent
    trash_root.rmdir()
    source = root / "a.txt"
    source.write_bytes(b"first")
    request = {"session_id": session_id, "path": source.name, "disposal": "trash"}
    refused = await desktop_helper.request(operation="workspace_delete", payload=request)
    assert (refused.get("error") or {}).get("code") == "trash_unavailable", refused
    assert not trash_root.exists()
    assert source.read_bytes() == b"first"
    trash_root.mkdir()
    ok_payload(reply=await desktop_helper.request(operation="workspace_delete", payload=request))
    assert not source.exists()
    source.write_bytes(b"second")
    ok_payload(reply=await desktop_helper.request(operation="workspace_delete", payload=request))
    assert not source.exists()
    assert (isolated_trash / "a.txt").read_bytes() == b"first"
    (suffixed,) = isolated_trash.glob("a ????????.txt")
    assert suffixed.read_bytes() == b"second"
    if sys.platform.startswith("linux"):
        info = (trash_root / "info" / "a.txt.trashinfo").read_text()
        assert info.startswith(f"[Trash Info]\nPath={source.as_posix()}\nDeletionDate=")
        assert (trash_root / "info" / f"{suffixed.name}.trashinfo").is_file()
    source.symlink_to(root / "taken.md")
    refused = await desktop_helper.request(operation="workspace_delete", payload=request)
    assert (refused.get("error") or {}).get("code") == "trash_unavailable", refused
    assert source.is_symlink()


class TestSymlinkLoopsDoNotLeakPaths:
    """A looped symlink answers a typed refusal and never reaches the helper's catch-all log."""

    async def test_1_a30_looped_workdir_answers_workspace_unavailable(
        self,
        *,
        desktop_helper: DesktopHelperProcess,
        tmp_path: Path,
        session_history_store: FilesystemSessionHistoryStore,
    ) -> None:
        """A session whose workdir is a symlink loop is unavailable, not an internal error."""
        looped = tmp_path / "looped-workdir-marker"
        looped.symlink_to(looped)
        session_id = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=looped
        )
        reply = await desktop_helper.request(
            operation="workspace_rename",
            payload={"session_id": session_id, "path": "a.md", "new_path": "b.md"},
        )
        assert (reply.get("error") or {}).get("code") == "workspace_unavailable", reply
        assert "looped-workdir-marker" not in (tmp_path / "helper.stderr").read_text(errors="replace")

    async def test_1_a31_looped_inner_path_answers_file_not_found(
        self, *, desktop_helper: DesktopHelperProcess, git_worktree: tuple[Path, str], tmp_path: Path
    ) -> None:
        """A read through ``l -> l`` is a missing file, not an internal error."""
        root, session_id = git_worktree
        (root / "loop-link-marker").symlink_to(root / "loop-link-marker")
        reply = await desktop_helper.request(
            operation="workspace_read", payload={"session_id": session_id, "path": "loop-link-marker/x"}
        )
        assert (reply.get("error") or {}).get("code") == "file_not_found", reply
        assert "loop-link-marker" not in (tmp_path / "helper.stderr").read_text(errors="replace")
