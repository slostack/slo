"""WorkspaceFileService lists, stats and reads one session's worktree (114.a.4 §6.3.4).

The session's ``session.json`` is written by the real history store, and every file is real.
Only the walk clock is injected, so the 2 s deadline can be reached without a slow disk.
"""

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import (
    DesktopRequestError,
    WorkspaceListFilesPayloadDAO,
    WorkspaceListPayloadDAO,
    WorkspaceReadPayloadDAO,
    WorkspaceStatPayloadDAO,
)
from src.desktop.workspace.dao import (
    WorkspaceFileIndexDAO,
    WorkspaceListResultDAO,
    WorkspaceReadResultDAO,
    WorkspaceStatResultDAO,
)
from src.desktop.workspace.limits import (
    EDIT_MAX_BYTES,
    LIST_MAX_ENTRIES,
    OPEN_MAX_BYTES,
    READ_CHUNK_MAX_BYTES,
)
from src.desktop.workspace.service import WorkspaceFileService
from src.desktop.workspace.session_workdir import SessionWorkdirResolver
from tests.desktop.conftest import register_session_metadata


class WorkspaceUnderTest:
    """A session whose workdir is a real folder, and the service that reads it."""

    def __init__(self, *, session_id: str, root: Path, service: WorkspaceFileService) -> None:
        """Hold the session, its worktree and the service.

        Args:
            session_id (str): Canonical id of the session.
            root (Path): The session's workdir.
            service (WorkspaceFileService): Service under test.
        """
        self.session_id: str = session_id
        self.root: Path = root
        self.service: WorkspaceFileService = service

    def write(self, *, relative: str, content: bytes) -> Path:
        """Write one file under the worktree, creating its folders.

        Args:
            relative (str): Posix path relative to the root.
            content (bytes): File bytes.

        Returns:
            Path: The written file.
        """
        path: Path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    async def read_whole(self, *, path: str) -> tuple[bytes, list[WorkspaceReadResultDAO]]:
        """Read a file chunk by chunk, as main does.

        Args:
            path (str): Path as the user wrote it.

        Returns:
            tuple[bytes, list[WorkspaceReadResultDAO]]: The joined bytes and every chunk response.
        """
        chunks: list[WorkspaceReadResultDAO] = []
        offset: int = 0
        while not chunks or not chunks[-1].is_last:
            chunk: WorkspaceReadResultDAO = await self.service.read_chunk(
                payload=WorkspaceReadPayloadDAO(session_id=self.session_id, path=path, offset_bytes=offset)
            )
            chunks.append(chunk)
            offset += len(base64.b64decode(chunk.chunk_base64))
        return b"".join(base64.b64decode(chunk.chunk_base64) for chunk in chunks), chunks


def still_clock() -> float:
    """A clock that never advances, so no walk reaches its deadline.

    Returns:
        float: Always 0.0.
    """
    return 0.0


def jumping_clock() -> Callable[[], float]:
    """Build a clock that reads 0 at the walk's start and 10 s at every later check.

    Returns:
        Callable[[], float]: The clock.
    """
    readings: Iterator[float] = iter([0.0])
    return lambda: next(readings, 10.0)


async def build_workspace(
    *,
    history_store: FilesystemSessionHistoryStore,
    root: Path,
    clock: Callable[[], float] = still_clock,
) -> WorkspaceUnderTest:
    """Register a session whose workdir is ``root`` and build the service over the real store.

    Args:
        history_store (FilesystemSessionHistoryStore): Real store under the per-test SLO_HOME.
        root (Path): Worktree folder; created here.
        clock (Callable[[], float]): Monotonic clock for walk deadlines.

    Returns:
        WorkspaceUnderTest: The session and its service.
    """
    root.mkdir(parents=True, exist_ok=True)
    session_id: str = str(uuid4())
    await register_session_metadata(history_store=history_store, session_id=session_id, workdir=root)
    service: WorkspaceFileService = WorkspaceFileService(
        workdirs=SessionWorkdirResolver(history_store=history_store), clock=clock
    )
    return WorkspaceUnderTest(session_id=session_id, root=root, service=service)


class TestListDirectory:
    """``list_directory`` shows one folder the way an explorer does."""

    async def test_lists_folders_first_then_files_case_insensitively_without_git_and_ignored(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """Folders come first, names sort without case, and .git and gitignored entries are hidden."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        (workspace.root / ".git").mkdir()
        workspace.write(relative=".gitignore", content=b"build/\n*.log\n")
        workspace.write(relative="build/out.js", content=b"x")
        workspace.write(relative="debug.log", content=b"x")
        workspace.write(relative="b.ts", content=b"bb")
        workspace.write(relative="A.ts", content=b"a")
        workspace.write(relative="src/z.ts", content=b"z")
        workspace.write(relative="Docs/readme.md", content=b"r")

        listing: WorkspaceListResultDAO = await workspace.service.list_directory(
            payload=WorkspaceListPayloadDAO(session_id=workspace.session_id, directory="")
        )

        assert [(entry.name, entry.kind) for entry in listing.entries] == [
            ("Docs", "directory"),
            ("src", "directory"),
            (".gitignore", "file"),
            ("A.ts", "file"),
            ("b.ts", "file"),
        ]
        assert listing.entries[4].size_bytes == 2
        assert listing.truncated is False

    async def test_lists_a_nested_folder_with_posix_paths(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """Entries of a nested folder carry their path from the root."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative="src/auth/session.ts", content=b"s")

        listing: WorkspaceListResultDAO = await workspace.service.list_directory(
            payload=WorkspaceListPayloadDAO(session_id=workspace.session_id, directory="src")
        )

        assert listing.directory == "src"
        assert [entry.path for entry in listing.entries] == ["src/auth"]

    async def test_stops_at_the_entry_limit(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A folder with 2,001 entries returns 2,000 and says it is truncated."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        for index in range(LIST_MAX_ENTRIES + 1):
            (workspace.root / f"f{index:05d}.txt").touch()

        listing: WorkspaceListResultDAO = await workspace.service.list_directory(
            payload=WorkspaceListPayloadDAO(session_id=workspace.session_id, directory="")
        )

        assert len(listing.entries) == LIST_MAX_ENTRIES
        assert listing.truncated is True

    async def test_stops_at_the_walk_deadline(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """When the clock passes 2 s, the listing returns what it has and says it is truncated."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w", clock=jumping_clock()
        )
        for index in range(600):
            (workspace.root / f"f{index:03d}.txt").touch()

        listing: WorkspaceListResultDAO = await workspace.service.list_directory(
            payload=WorkspaceListPayloadDAO(session_id=workspace.session_id, directory="")
        )

        assert listing.truncated is True
        assert len(listing.entries) < 600


class TestListFiles:
    """``list_files`` is the quick-open index: every file, gitignore-aware, bounded."""

    async def test_lists_every_file_sorted_without_ignored_or_git(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """Nested files are listed with posix paths; ignored folders and .git are skipped."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative=".git/HEAD", content=b"ref")
        workspace.write(relative=".gitignore", content=b"node_modules/\n")
        workspace.write(relative="node_modules/lib/index.js", content=b"x")
        workspace.write(relative="src/b.ts", content=b"x")
        workspace.write(relative="src/auth/a.ts", content=b"x")
        workspace.write(relative="README.md", content=b"x")

        index: WorkspaceFileIndexDAO = await workspace.service.list_files(
            payload=WorkspaceListFilesPayloadDAO(session_id=workspace.session_id)
        )

        assert index.paths == [".gitignore", "README.md", "src/auth/a.ts", "src/b.ts"]
        assert index.truncated is False

    async def test_stops_at_the_path_count_limit(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """More files than FILE_INDEX_MAX_PATHS returns exactly that many, truncated."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        for index in range(15_001):
            (workspace.root / f"{index:05d}").touch()

        index_result: WorkspaceFileIndexDAO = await workspace.service.list_files(
            payload=WorkspaceListFilesPayloadDAO(session_id=workspace.session_id)
        )

        assert len(index_result.paths) == 15_000
        assert index_result.truncated is True

    async def test_stops_at_the_encoded_size_limit(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """Long names stop the index at 1.5 MiB of encoded paths, below the path count limit."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        for index in range(7_000):
            (workspace.root / f"{index:05d}{'n' * 240}").touch()

        index_result: WorkspaceFileIndexDAO = await workspace.service.list_files(
            payload=WorkspaceListFilesPayloadDAO(session_id=workspace.session_id)
        )

        assert index_result.truncated is True
        assert len(index_result.model_dump_json()) <= 1_572_864 + 64
        assert 5_000 < len(index_result.paths) < 7_000

    async def test_stops_at_the_walk_deadline(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """When the clock passes 2 s, the index returns what it has and says it is truncated."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w", clock=jumping_clock()
        )
        for index in range(600):
            (workspace.root / f"f{index:03d}.txt").touch()

        index_result: WorkspaceFileIndexDAO = await workspace.service.list_files(
            payload=WorkspaceListFilesPayloadDAO(session_id=workspace.session_id)
        )

        assert index_result.truncated is True
        assert len(index_result.paths) < 600


class TestReadChunk:
    """``read_chunk`` sends a file in bounded chunks with a version that identifies the bytes."""

    async def test_chunks_join_to_the_file_bytes_with_one_version(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A 2 MiB file arrives in three chunks; the joined bytes equal the file and every chunk has one version."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        content: bytes = (b"0123456789abcdef\n" * 130_000)[: 2 * 1024 * 1024]
        workspace.write(relative="big.txt", content=content)

        joined, chunks = await workspace.read_whole(path="big.txt")

        assert joined == content
        assert len(chunks) == 3
        assert all(len(base64.b64decode(chunk.chunk_base64)) <= READ_CHUNK_MAX_BYTES for chunk in chunks)
        assert [chunk.is_last for chunk in chunks] == [False, False, True]
        assert {chunk.version for chunk in chunks} == {chunks[0].version}
        assert chunks[0].version.sha256 == hashlib.sha256(content).hexdigest()
        assert chunks[0].read_only_reason == "over_edit_limit"

    async def test_small_text_file_is_one_editable_chunk(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A small file is one chunk with no read-only reason and its normalised path."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative="src/app.ts", content=b"export const a = 1\n")

        chunk: WorkspaceReadResultDAO = await workspace.service.read_chunk(
            payload=WorkspaceReadPayloadDAO(session_id=workspace.session_id, path="./src/app.ts")
        )

        assert chunk.path == "src/app.ts"
        assert chunk.is_last is True
        assert chunk.read_only_reason is None
        assert chunk.total_bytes == 19

    async def test_binary_file_sends_no_bytes(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A NUL in the first 8 KiB marks the file binary; no chunk is sent."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative="logo.png", content=b"\x89PNG\x00\x01\x02" * 100)

        chunk: WorkspaceReadResultDAO = await workspace.service.read_chunk(
            payload=WorkspaceReadPayloadDAO(session_id=workspace.session_id, path="logo.png")
        )

        assert (chunk.is_binary, chunk.chunk_base64, chunk.is_last) == (True, "", True)
        assert chunk.read_only_reason == "binary"

    async def test_binary_file_returns_two_chunks_when_requested(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """Binary chunks preserve bytes, offsets and binary metadata when explicitly requested."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        content: bytes = b"\x89PNG\r\n\x1a\n\x00abcdefghijk"
        workspace.write(relative="logo.png", content=content)
        first: WorkspaceReadResultDAO = await workspace.service.read_chunk(
            payload=WorkspaceReadPayloadDAO(
                session_id=workspace.session_id, path="logo.png", max_bytes=10, include_binary=True
            )
        )
        second: WorkspaceReadResultDAO = await workspace.service.read_chunk(
            payload=WorkspaceReadPayloadDAO(
                session_id=workspace.session_id,
                path="logo.png",
                offset_bytes=10,
                max_bytes=10,
                include_binary=True,
            )
        )

        assert base64.b64decode(first.chunk_base64) + base64.b64decode(second.chunk_base64) == content
        assert [first.is_last, second.is_last] == [False, True]
        assert [first.offset_bytes, second.offset_bytes] == [0, 10]
        assert all(
            chunk.is_binary and chunk.read_only_reason == "binary" and chunk.line_ending == "none"
            for chunk in (first, second)
        )
        assert first.version == second.version

    async def test_png_sends_no_bytes_when_binary_is_not_requested(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """The default preserves the empty binary response for the same PNG bytes."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative="logo.png", content=b"\x89PNG\r\n\x1a\n\x00abcdefghijk")

        chunk: WorkspaceReadResultDAO = await workspace.service.read_chunk(
            payload=WorkspaceReadPayloadDAO(session_id=workspace.session_id, path="logo.png")
        )

        assert (chunk.chunk_base64, chunk.is_last, chunk.is_binary) == ("", True, True)
        assert (chunk.read_only_reason, chunk.line_ending) == ("binary", "none")

    async def test_binary_read_refuses_path_outside_worktree(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """Opting into binary reads does not bypass worktree confinement."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        (tmp_path / "outside.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00")

        with pytest.raises(DesktopRequestError) as refusal:
            await workspace.service.read_chunk(
                payload=WorkspaceReadPayloadDAO(
                    session_id=workspace.session_id, path="../outside.png", include_binary=True
                )
            )

        assert refusal.value.error.code == "path_outside_worktree"

    async def test_file_over_the_open_limit_is_cut_at_five_mebibytes(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """Only the first 5 MiB of a larger file is sent, marked truncated."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative="huge.txt", content=b"x" * (OPEN_MAX_BYTES + 10))

        joined, chunks = await workspace.read_whole(path="huge.txt")

        assert len(joined) == OPEN_MAX_BYTES
        assert chunks[-1].read_only_reason == "truncated_at_open_limit"
        assert chunks[-1].total_bytes == OPEN_MAX_BYTES + 10

    async def test_file_just_over_the_edit_limit_is_read_only(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """One byte over 1 MiB opens read-only."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative="a.txt", content=b"x" * (EDIT_MAX_BYTES + 1))

        _joined, chunks = await workspace.read_whole(path="a.txt")

        assert chunks[0].read_only_reason == "over_edit_limit"

    @pytest.mark.parametrize(
        ("content", "line_ending"),
        [(b"a\nb\n", "lf"), (b"a\r\nb\r\n", "crlf"), (b"a\r\nb\n", "mixed"), (b"ab", "none")],
    )
    async def test_line_ending_is_sniffed(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
        content: bytes,
        line_ending: str,
    ) -> None:
        """LF, CRLF, mixed and no line breaks are told apart."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative="a.txt", content=content)

        chunk: WorkspaceReadResultDAO = await workspace.service.read_chunk(
            payload=WorkspaceReadPayloadDAO(session_id=workspace.session_id, path="a.txt")
        )

        assert chunk.line_ending == line_ending

    async def test_file_changed_between_chunks_shows_a_new_version(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A write between two chunk requests changes the version of the second chunk."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        path: Path = workspace.write(relative="a.txt", content=b"a" * (READ_CHUNK_MAX_BYTES + 5))
        first: WorkspaceReadResultDAO = await workspace.service.read_chunk(
            payload=WorkspaceReadPayloadDAO(session_id=workspace.session_id, path="a.txt")
        )
        path.write_bytes(b"b" * (READ_CHUNK_MAX_BYTES + 9))
        os.utime(path, ns=(first.version.mtime_ns + 5_000_000_000, first.version.mtime_ns + 5_000_000_000))

        second: WorkspaceReadResultDAO = await workspace.service.read_chunk(
            payload=WorkspaceReadPayloadDAO(
                session_id=workspace.session_id, path="a.txt", offset_bytes=READ_CHUNK_MAX_BYTES
            )
        )

        assert second.version != first.version
        assert second.version.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()

    async def test_folder_is_not_a_file(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """Reading a folder is refused with not_a_file."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        (workspace.root / "src").mkdir()

        with pytest.raises(DesktopRequestError) as refusal:
            await workspace.service.read_chunk(
                payload=WorkspaceReadPayloadDAO(session_id=workspace.session_id, path="src")
            )

        assert refusal.value.error.code == "not_a_file"


class TestStat:
    """``stat`` answers per path; one bad path does not fail the others."""

    async def test_batch_with_one_bad_path_returns_the_other_items(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A good file returns its entry and stamp; an escape returns its error in place."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        path: Path = workspace.write(relative="src/app.ts", content=b"abc")

        result: WorkspaceStatResultDAO = await workspace.service.stat(
            payload=WorkspaceStatPayloadDAO(session_id=workspace.session_id, paths=["src/app.ts", "../x"])
        )

        good, bad = result.items
        assert good.outcome == "ok"
        assert good.entry is not None and good.entry.kind == "file"
        assert good.stamp is not None and good.stamp.size_bytes == 3
        assert good.stamp.mtime_ns == path.stat().st_mtime_ns
        assert bad.outcome == "error"
        assert bad.error is not None and bad.error.code == "path_outside_worktree"


class TestSessionWorkdir:
    """The worktree always comes from the session's own metadata."""

    async def test_unknown_session_is_not_found(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A canonical id without session.json is session_not_found."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )

        with pytest.raises(DesktopRequestError) as refusal:
            await workspace.service.list_files(payload=WorkspaceListFilesPayloadDAO(session_id=str(uuid4())))

        assert refusal.value.error.code == "session_not_found"

    async def test_missing_workdir_is_workspace_unavailable(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A session whose folder was deleted reports workspace_unavailable."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.root.rmdir()

        with pytest.raises(DesktopRequestError) as refusal:
            await workspace.service.list_files(
                payload=WorkspaceListFilesPayloadDAO(session_id=workspace.session_id)
            )

        assert refusal.value.error.code == "workspace_unavailable"
