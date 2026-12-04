"""Journey tests for the workspace operations of ``slo desktop-helper`` (114.a.4 §6.3.4).

The real helper runs as a subprocess over pipes. The session's ``session.json`` is written by the
real history store and names a real worktree under ``tmp_path``; every file is real.
"""

from __future__ import annotations

import base64
import time
from pathlib import Path
from uuid import uuid4

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import MAX_FRAME_BYTES
from tests.desktop.conftest import DesktopHelperProcess, JsonFrame, register_session_metadata

_MAIN_REQUEST_TIMEOUT_SECONDS: float = 10.0
"""Electron main's timer per request, started at send (sloHelperProcess.ts)."""


async def seed_worktree(*, history_store: FilesystemSessionHistoryStore, root: Path) -> str:
    """Write a small worktree and a session whose workdir is that worktree.

    Args:
        history_store (FilesystemSessionHistoryStore): Real store under the per-test SLO_HOME.
        root (Path): Worktree folder to create.

    Returns:
        str: The session id.
    """
    (root / "src" / "auth").mkdir(parents=True)
    (root / "src" / "auth" / "session.ts").write_text("export const line = 1\n" * 50, encoding="utf-8")
    (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
    (root / "dist").mkdir()
    (root / "dist" / "bundle.js").write_text("x", encoding="utf-8")
    session_id: str = str(uuid4())
    await register_session_metadata(history_store=history_store, session_id=session_id, workdir=root)
    return session_id


class TestWorkspaceOperationsOverPipes:
    """The four read-side operations answer over the real wire."""

    async def test_list_read_stat_and_index_over_pipes(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """list, list_files, read and stat each answer ok with the worktree's content."""
        root: Path = tmp_path / "worktree"
        session_id: str = await seed_worktree(history_store=session_history_store, root=root)

        listing: JsonFrame = await desktop_helper.request(
            operation="workspace_list", payload={"session_id": session_id, "directory": ""}
        )
        index: JsonFrame = await desktop_helper.request(
            operation="workspace_list_files", payload={"session_id": session_id}
        )
        read: JsonFrame = await desktop_helper.request(
            operation="workspace_read", payload={"session_id": session_id, "path": "src/auth/session.ts"}
        )
        stat: JsonFrame = await desktop_helper.request(
            operation="workspace_stat", payload={"session_id": session_id, "paths": ["src/auth/session.ts"]}
        )

        assert [entry["name"] for entry in listing["payload"]["entries"]] == ["src", ".gitignore"]
        assert index["payload"] == {"paths": [".gitignore", "src/auth/session.ts"], "truncated": False}
        assert (
            base64.b64decode(read["payload"]["chunk_base64"]) == (root / "src/auth/session.ts").read_bytes()
        )
        assert read["payload"]["is_last"] is True
        assert read["payload"]["version"]["mtime_ns"] == str(
            (root / "src/auth/session.ts").stat().st_mtime_ns
        )
        assert stat["payload"]["items"][0]["outcome"] == "ok"

    async def test_three_mebibyte_file_arrives_in_four_chunks_under_the_frame_limit(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """Each chunk response is its own frame, well under MAX_FRAME_BYTES; the chunks join to the file."""
        root: Path = tmp_path / "worktree"
        session_id: str = await seed_worktree(history_store=session_history_store, root=root)
        content: bytes = bytes(range(256)).replace(b"\x00", b"\x01") * (3 * 1024 * 4)
        (root / "big.bin.txt").write_bytes(content)

        chunks: list[bytes] = []
        is_last: bool = False
        while not is_last:
            await desktop_helper.send_request(
                operation="workspace_read",
                payload={
                    "session_id": session_id,
                    "path": "big.bin.txt",
                    "offset_bytes": sum(map(len, chunks)),
                },
            )
            frame_line: JsonFrame = await desktop_helper.read_frame()
            assert len(str(frame_line).encode("utf-8")) < MAX_FRAME_BYTES
            chunks.append(base64.b64decode(frame_line["payload"]["chunk_base64"]))
            is_last = frame_line["payload"]["is_last"]

        assert len(content) == 3 * 1024 * 1024
        assert len(chunks) == 4
        assert b"".join(chunks) == content


class TestWorkspaceRefusals:
    """Requests the helper must refuse come back as error responses with stable codes."""

    async def test_unknown_session_is_session_not_found(self, desktop_helper: DesktopHelperProcess) -> None:
        """A session the store does not know is refused before any file is touched."""
        response: JsonFrame = await desktop_helper.request(
            operation="workspace_list_files", payload={"session_id": str(uuid4())}
        )

        assert response["error"]["code"] == "session_not_found"

    async def test_extra_payload_key_is_invalid_request(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A desktop-only key such as node_id must never reach the helper; if it does, it is refused."""
        session_id: str = await seed_worktree(history_store=session_history_store, root=tmp_path / "worktree")

        response: JsonFrame = await desktop_helper.request(
            operation="workspace_read", payload={"session_id": session_id, "path": "a", "node_id": "local"}
        )

        assert response["error"]["code"] == "invalid_request"

    async def test_escape_attempts_are_refused(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """``..``, an absolute outside path and an escaping symlink are refused; .git is invalid."""
        root: Path = tmp_path / "worktree"
        session_id: str = await seed_worktree(history_store=session_history_store, root=root)
        (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
        (root / "escape.txt").symlink_to(tmp_path / "secret.txt")
        (root / ".git").mkdir()
        (root / ".git" / "config").write_text("[core]", encoding="utf-8")

        codes: list[str] = []
        for raw_path in ("../secret.txt", str(tmp_path / "secret.txt"), "escape.txt", ".git/config"):
            response: JsonFrame = await desktop_helper.request(
                operation="workspace_read", payload={"session_id": session_id, "path": raw_path}
            )
            codes.append(response["error"]["code"])

        assert codes == [
            "path_outside_worktree",
            "path_outside_worktree",
            "path_outside_worktree",
            "path_invalid",
        ]


class TestHelperStaysResponsive:
    """A workspace walk never holds the serial helper long enough to time out the request behind it."""

    async def test_prompt_queued_behind_a_listing_is_answered_within_main_timeout(
        self,
        desktop_helper: DesktopHelperProcess,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A list_sessions sent right after a large list_files is answered after it, within 10 s of being sent."""
        root: Path = tmp_path / "worktree"
        session_id: str = await seed_worktree(history_store=session_history_store, root=root)
        for folder_index in range(40):
            folder: Path = root / f"pkg{folder_index:02d}"
            folder.mkdir()
            for file_index in range(100):
                (folder / f"module{file_index:03d}.ts").touch()

        listing_request_id: str = await desktop_helper.send_request(
            operation="workspace_list_files", payload={"session_id": session_id}
        )
        sent_at: float = time.monotonic()
        sessions_request_id: str = await desktop_helper.send_request(operation="list_sessions")
        first: JsonFrame = await desktop_helper.read_frame()
        second: JsonFrame = await desktop_helper.read_frame()
        answered_after_seconds: float = time.monotonic() - sent_at

        assert first["request_id"] == listing_request_id
        assert len(first["payload"]["paths"]) == 4_002
        assert second["request_id"] == sessions_request_id
        assert second["outcome"] == "ok"
        assert answered_after_seconds < _MAIN_REQUEST_TIMEOUT_SECONDS
