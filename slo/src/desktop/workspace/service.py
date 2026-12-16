"""Reads, lists and writes the files of one session's worktree for the desktop editor (114.a.4, 114.a.5 §6.3.4).

Every operation resolves the session's workdir, confines each path with ``WorktreeConfinement``, runs
its blocking I/O in a worker thread, and finishes well inside the 3 s budget (D14): walks stop at the
2 s deadline and report ``truncated``; a large file is several short chunk requests, never one long one. A write
is one request of at most 1 MiB, checked against the version it replaces (D13) and replaced atomically.

Paths and file content are never logged: the helper log may be copied into bug reports.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import os
import stat as stat_mode
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Optional, Protocol

from config.logger import log_info, log_warning
from src.agents.tools._gitignore import GitignoreFilter
from src.desktop.protocol import (
    DesktopRequestError,
    WorkspaceCreateFolderPayloadDAO,
    WorkspaceDeletePayloadDAO,
    WorkspaceRenamePayloadDAO,
    WorkspaceGitStatusPayloadDAO,
    WorkspaceHeadTextPayloadDAO,
    WorkspaceListFilesPayloadDAO,
    WorkspaceListPayloadDAO,
    WorkspaceReadPayloadDAO,
    WorkspaceStatPayloadDAO,
)
from src.desktop.workspace.atomic_write import WriteCommit, write_text_atomically
from src.desktop.workspace.dao import (
    FileStampDAO,
    FileVersionDAO,
    LineEnding,
    ReadOnlyReason,
    WorkspaceCreateFilePayloadDAO,
    WorkspaceDeleteResultDAO,
    WorkspaceEntryDAO,
    WorkspaceEntryPathResultDAO,
    WorkspaceRenameResultDAO,
    WorkspaceFileIndexDAO,
    WorkspaceGitStatusResultDAO,
    WorkspaceHeadTextResultDAO,
    WorkspaceListResultDAO,
    WorkspaceReadResultDAO,
    WorkspaceStatItemDAO,
    WorkspaceStatResultDAO,
    WorkspaceWritePayloadDAO,
    WorkspaceWriteResultDAO,
    WritePrecondition,
)
from src.desktop.workspace.git_status import read_git_status
from src.desktop.workspace.head_text import GitRunner, SubprocessGitRunner, read_head_text
from src.desktop.workspace.limits import (
    BINARY_SNIFF_BYTES,
    EDIT_MAX_BYTES,
    FILE_INDEX_MAX_BYTES,
    FILE_INDEX_MAX_PATHS,
    LINE_ENDING_SNIFF_BYTES,
    LIST_MAX_ENTRIES,
    OPEN_MAX_BYTES,
    VERSION_CACHE_ENTRIES,
    WALK_CLOCK_CHECK_EVERY,
    WALK_DEADLINE_SECONDS,
)
from src.desktop.workspace.no_replace_rename import NoReplaceRenamer, NoReplaceRenameUnsupportedError
from src.desktop.workspace.session_workdir import WorkdirSource
from src.desktop.workspace.tombstones import TombstoneSweeper, is_reserved_entry_name
from src.desktop.workspace.trash import NodeTrash, TrashUnavailableError
from src.utils.worktree_path import ConfinedPathDAO, WorktreeConfinement

__all__ = ["FileVersionCache", "PositionalFile", "WorkspaceFileService", "read_chunk_from_file"]

_GIT_FOLDER_NAME: str = ".git"
_HASH_BLOCK_BYTES: int = 1_048_576
_REFUSAL_CODES: frozenset[str] = frozenset({"path_invalid", "path_outside_worktree"})
_JSON_ARRAY_BRACKETS_BYTES: int = 2


class WorkspaceFileService:
    """Reads, lists and writes the files of one session's worktree.

    WHAT: Serves ``workspace_stat``, ``workspace_list``, ``workspace_list_files``, ``workspace_read``,
        ``workspace_write``, (114.a.6) ``workspace_head_text`` and (114.b.E) ``workspace_git_status``.
    WHO: ``DesktopHelper._dispatch`` calls one method per request.
    WHEN: For as long as the helper runs. It keeps the hashes of the last few files read, so the chunks
        of one file do not hash it again.
    """

    def __init__(
        self,
        *,
        workdirs: WorkdirSource,
        clock: Callable[[], float] = time.monotonic,
        git: GitRunner = SubprocessGitRunner(),
        trash: NodeTrash | None = None,
        renamer: NoReplaceRenamer | None = None,
        tombstones: TombstoneSweeper | None = None,
    ) -> None:
        """Compose the service.

        Args:
            workdirs (WorkdirSource): Gives each session's workdir (or, 114.b.S, the user skills folder).
            clock (Callable[[], float], optional): Monotonic seconds for walk deadlines. Tests pass a scripted one.
            git (GitRunner, optional): Runs ``git show`` for HEAD text (114.a.6) and ``git status`` (114.b.E).
        """
        self._workdirs: WorkdirSource = workdirs
        self._clock: Callable[[], float] = clock
        self._git: GitRunner = git
        self._versions: FileVersionCache = FileVersionCache()
        self._renamer: NoReplaceRenamer = renamer if renamer is not None else NoReplaceRenamer()
        self._trash: NodeTrash = trash if trash is not None else NodeTrash(renamer=self._renamer)
        self._tombstones: TombstoneSweeper = tombstones if tombstones is not None else TombstoneSweeper()

    async def stat(self, *, payload: WorkspaceStatPayloadDAO) -> WorkspaceStatResultDAO:
        """Report the entry and stamp of each path; a failed path becomes an error item.

        Args:
            payload (WorkspaceStatPayloadDAO): Session and up to 32 paths.

        Returns:
            WorkspaceStatResultDAO: One item per path, in order.

        Raises:
            DesktopRequestError: ``session_not_found`` or ``workspace_unavailable`` for the session itself.
        """
        confinement: WorktreeConfinement = await self._confinement_for(session_id=payload.session_id)
        items: list[WorkspaceStatItemDAO] = await asyncio.to_thread(
            lambda: [
                self._stat_one(confinement=confinement, raw_path=raw_path, session_id=payload.session_id)
                for raw_path in payload.paths
            ]
        )
        return WorkspaceStatResultDAO(items=items)

    async def list_directory(self, *, payload: WorkspaceListPayloadDAO) -> WorkspaceListResultDAO:
        """List one folder: folders first, then files, names compared without case.

        ``.git`` and gitignored entries are hidden. At most LIST_MAX_ENTRIES entries; the scan also stops
        at the walk deadline. Either limit sets ``truncated``.

        Args:
            payload (WorkspaceListPayloadDAO): Session and folder ('' for the root).

        Returns:
            WorkspaceListResultDAO: The folder's entries.

        Raises:
            DesktopRequestError: A confinement code, or ``path_invalid`` when the path is not a folder.
        """
        confinement: WorktreeConfinement = await self._confinement_for(session_id=payload.session_id)
        return await asyncio.to_thread(self._list_directory_sync, confinement=confinement, payload=payload)

    async def list_files(self, *, payload: WorkspaceListFilesPayloadDAO) -> WorkspaceFileIndexDAO:
        """Index every file of the worktree for quick open, gitignore-aware and bounded.

        The walk does not follow symlinked folders. It stops at FILE_INDEX_MAX_PATHS paths, at
        FILE_INDEX_MAX_BYTES of encoded paths, or at the walk deadline, and then sets ``truncated``.

        Args:
            payload (WorkspaceListFilesPayloadDAO): The session.

        Returns:
            WorkspaceFileIndexDAO: Sorted posix paths relative to the root.

        Raises:
            DesktopRequestError: ``session_not_found`` or ``workspace_unavailable``.
        """
        confinement: WorktreeConfinement = await self._confinement_for(session_id=payload.session_id)
        return await asyncio.to_thread(
            _index_files, root=confinement.root_entry().absolute, deadline=self._deadline()
        )

    async def read_chunk(self, *, payload: WorkspaceReadPayloadDAO) -> WorkspaceReadResultDAO:
        """Return one chunk of a file with the file's version.

        A binary file (NUL in the first 8 KiB) sends no bytes. A file over OPEN_MAX_BYTES sends only its first
        5 MiB. ``version.sha256`` hashes those first ``min(size, 5 MiB)`` bytes; it is reused for later chunks
        while the stamp is unchanged, so every chunk of an unchanged file carries the same version.

        Args:
            payload (WorkspaceReadPayloadDAO): Session, path, offset, chunk size and binary opt-in.

        Returns:
            WorkspaceReadResultDAO: The chunk; empty and last for a binary file unless it opts in.

        Raises:
            DesktopRequestError: A confinement code, ``not_a_file`` for a folder, or ``internal_error``
                with a fixed permission message when access is denied.
        """
        try:
            confinement: WorktreeConfinement = await self._confinement_for(session_id=payload.session_id)
            chunk: WorkspaceReadResultDAO = await asyncio.to_thread(
                self._read_chunk_sync, confinement=confinement, payload=payload
            )
        except PermissionError:
            raise DesktopRequestError(code="internal_error", message="Permission denied.") from None
        log_info(
            msg="desktop_workspace_read",
            session_id=payload.session_id,
            size_bytes=chunk.total_bytes,
            is_last=chunk.is_last,
        )
        return chunk

    async def write_file(self, *, payload: WorkspaceWritePayloadDAO) -> WorkspaceWriteResultDAO:
        """Replace (or create) one file atomically, only if it is still the version the editor names.

        ``version_matches`` reads the target (at most EDIT_MAX_BYTES + 1 bytes) and accepts only when its sha256
        equals ``expected_version.sha256``; the stamp alone is never trusted, because a coarse-mtime filesystem can
        keep ``(mtime_ns, size)`` equal across an agent edit. ``must_not_exist`` accepts only a missing file. The
        check runs again right before ``os.replace``.

        Args:
            payload (WorkspaceWritePayloadDAO): Session, path, the whole new content and the precondition.

        Returns:
            WorkspaceWriteResultDAO: The normalised path and the version of the bytes written.

        Raises:
            DesktopRequestError: ``invalid_request`` for bad base64; ``file_too_large`` over 1 MiB;
                ``file_read_only`` for bytes that are not UTF-8; a confinement code; ``not_a_file`` for a folder;
                ``file_changed`` when the precondition fails.
        """
        confinement: WorktreeConfinement = await self._confinement_for(session_id=payload.session_id)
        try:
            written: WorkspaceWriteResultDAO = await asyncio.to_thread(
                self._write_sync, confinement=confinement, payload=payload
            )
        except DesktopRequestError as refusal:
            if refusal.error.code == "file_changed":
                log_warning(msg="desktop_workspace_write_conflict", session_id=payload.session_id)
            raise
        log_info(
            msg="desktop_workspace_write",
            session_id=payload.session_id,
            size_bytes=written.version.size_bytes,
            precondition=payload.precondition,
        )
        return written

    async def create_file(self, *, payload: WorkspaceCreateFilePayloadDAO) -> WorkspaceWriteResultDAO:
        """Create a UTF-8 file without replacing any entry at its final name.

        Args:
            payload (WorkspaceCreateFilePayloadDAO): Session, path and text content.

        Returns:
            WorkspaceWriteResultDAO: The normalised path and the version of the bytes written.

        Raises:
            DesktopRequestError: ``session_not_found`` or ``workspace_unavailable`` for the session itself;
                a confinement code (``path_invalid``, ``path_outside_worktree``, ``file_not_found``);
                ``invalid_request`` for text that is not UTF-8; ``file_too_large`` over 1 MiB;
                ``file_exists`` when an entry already has that name; ``rename_unsupported`` when the node
                cannot refuse replacement; ``internal_error`` for another filesystem failure.
        """
        confinement = await self._confinement_for(session_id=payload.session_id)
        return await asyncio.to_thread(
            self._write_sync, confinement=confinement, payload=payload, commit="create_only"
        )

    async def create_folder(self, *, payload: WorkspaceCreateFolderPayloadDAO) -> WorkspaceEntryPathResultDAO:
        """Create one folder in an existing bound parent.

        Args:
            payload (WorkspaceCreateFolderPayloadDAO): Session and folder path.

        Returns:
            WorkspaceEntryPathResultDAO: The normalised path of the new folder.

        Raises:
            DesktopRequestError: ``session_not_found`` or ``workspace_unavailable`` for the session itself;
                a confinement code (``path_invalid``, ``path_outside_worktree``, ``file_not_found``);
                ``file_exists`` when an entry already has that name; ``internal_error`` for another
                filesystem failure.
        """
        confinement = await self._confinement_for(session_id=payload.session_id)
        return await asyncio.to_thread(self._create_folder_sync, confinement=confinement, payload=payload)

    async def rename_entry(self, *, payload: WorkspaceRenamePayloadDAO) -> WorkspaceRenameResultDAO:
        """Move an entry without replacing a destination, preserving recovery on partial failure.

        Args:
            payload (WorkspaceRenamePayloadDAO): Session, source path and new path.

        Returns:
            WorkspaceRenameResultDAO: The normalised paths and the outcome; ``stopped_halfway`` carries
                the recovery path.

        Raises:
            DesktopRequestError: ``session_not_found`` or ``workspace_unavailable`` for the session itself;
                a confinement code (``path_invalid``, ``path_outside_worktree``, ``file_not_found``);
                ``path_invalid`` when a folder would move into itself; ``file_exists`` when the destination
                exists; ``rename_unsupported`` when the node cannot refuse replacement; ``internal_error``
                for another filesystem failure.
        """
        confinement = await self._confinement_for(session_id=payload.session_id)
        return await asyncio.to_thread(self._rename_entry_sync, confinement=confinement, payload=payload)

    async def delete_entry(self, *, payload: WorkspaceDeletePayloadDAO) -> WorkspaceDeleteResultDAO:
        """Dispose of the entry itself using only the requested mode.

        Args:
            payload (WorkspaceDeletePayloadDAO): Session, path and disposal (``trash`` or ``permanent``).

        Returns:
            WorkspaceDeleteResultDAO: The normalised path and the committed disposal.

        Raises:
            DesktopRequestError: ``session_not_found`` or ``workspace_unavailable`` for the session itself;
                a confinement code (``path_invalid``, ``path_outside_worktree``, ``file_not_found``);
                ``trash_unavailable`` with a path-free reason when the Trash refuses (no permanent
                fallback happens); ``rename_unsupported`` when a permanent folder delete cannot commit its
                tombstone; ``internal_error`` for another filesystem failure.
        """
        confinement = await self._confinement_for(session_id=payload.session_id)
        return await asyncio.to_thread(self._delete_entry_sync, confinement=confinement, payload=payload)

    def _create_folder_sync(
        self, *, confinement: WorktreeConfinement, payload: WorkspaceCreateFolderPayloadDAO
    ) -> WorkspaceEntryPathResultDAO:
        """Bind the parent, create the directory and report its confined name."""
        with _entry_errors(), confinement.bind_entry(raw_path=payload.path, must_exist=False) as entry:
            entry.create_folder()
            return WorkspaceEntryPathResultDAO(path=entry.relative)

    def _rename_entry_sync(
        self, *, confinement: WorktreeConfinement, payload: WorkspaceRenamePayloadDAO
    ) -> WorkspaceRenameResultDAO:
        """Rename through both bound parents and preserve a stopped rename's path."""
        with (
            _entry_errors(),
            confinement.bind_entry(raw_path=payload.path, must_exist=True) as source,
            confinement.bind_entry(raw_path=payload.new_path, must_exist=False) as target,
        ):
            status = source.require_status()
            if source.contains_parent_of(target=target, status=status):
                raise DesktopRequestError(
                    code="path_invalid", message="A folder cannot be moved into itself."
                )
            if source.is_case_alias_of(target=target, status=status):
                outcome = source.rename_case_only(new_name=target.name, renamer=self._renamer)
            else:
                outcome = source.rename_to(target=target, renamer=self._renamer)
            return WorkspaceRenameResultDAO(
                path=source.relative,
                new_path=target.relative,
                outcome=outcome.outcome,
                recovery_path=(
                    "/".join((*source.parent_parts, outcome.recovery_name))
                    if outcome.recovery_name is not None
                    else None
                ),
            )

    def _delete_entry_sync(
        self, *, confinement: WorktreeConfinement, payload: WorkspaceDeletePayloadDAO
    ) -> WorkspaceDeleteResultDAO:
        """Apply the chosen disposal mode without fallback."""
        with _entry_errors(), confinement.bind_entry(raw_path=payload.path, must_exist=True) as entry:
            if payload.disposal == "trash":
                entry.move_to_trash(trash=self._trash)
            else:
                entry.remove_permanently(renamer=self._renamer, sweeper=self._tombstones)
            return WorkspaceDeleteResultDAO(path=entry.relative, disposal=payload.disposal)

    async def head_text(self, *, payload: WorkspaceHeadTextPayloadDAO) -> WorkspaceHeadTextResultDAO:
        """Return the committed (HEAD) version of one file, for the diff editor (114.a.6).

        The path is confined like every other operation but need not exist on disk: a file deleted in the working
        tree still has a HEAD version. Git runs in the workdir with a 3 s timeout.

        Args:
            payload (WorkspaceHeadTextPayloadDAO): Session and path.

        Returns:
            WorkspaceHeadTextResultDAO: The HEAD text, or why there is none.

        Raises:
            DesktopRequestError: A confinement code, ``not_a_file`` for a folder, or ``internal_error`` when git
                timed out or failed.
        """
        confinement: WorktreeConfinement = await self._confinement_for(session_id=payload.session_id)
        confined: ConfinedPathDAO = await asyncio.to_thread(
            _confine,
            confinement=confinement,
            raw_path=payload.path,
            must_exist=False,
            session_id=payload.session_id,
        )
        if confined.absolute.is_dir():
            raise DesktopRequestError(code="not_a_file", message="That path is a folder, not a file.")
        result: WorkspaceHeadTextResultDAO = await asyncio.to_thread(
            read_head_text,
            root=confinement.root_entry().absolute,
            relative_path=confined.relative,
            runner=self._git,
        )
        log_info(
            msg="desktop_workspace_head_text",
            session_id=payload.session_id,
            exists_in_head=result.exists_in_head,
        )
        return result

    async def git_status(self, *, payload: WorkspaceGitStatusPayloadDAO) -> WorkspaceGitStatusResultDAO:
        """Return the branch and the changed files of the session's worktree, for the editor (114.b.E).

        Git runs in the resolved workdir; every reported path lies under it. Both git commands together stop
        within the 3 s operation budget (D14).

        Args:
            payload (WorkspaceGitStatusPayloadDAO): The session.

        Returns:
            WorkspaceGitStatusResultDAO: The branch and the changes, or ``is_repository = false``.

        Raises:
            DesktopRequestError: ``session_not_found`` or ``workspace_unavailable`` for the session, or
                ``internal_error`` when git timed out or failed.
        """
        confinement: WorktreeConfinement = await self._confinement_for(session_id=payload.session_id)
        result: WorkspaceGitStatusResultDAO = await asyncio.to_thread(
            read_git_status, root=confinement.root_entry().absolute, runner=self._git
        )
        log_info(
            msg="desktop_workspace_git_status",
            session_id=payload.session_id,
            change_count=len(result.changes),
            truncated=result.truncated,
        )
        return result

    async def _confinement_for(self, *, session_id: str) -> WorktreeConfinement:
        """Build the confinement of one session's worktree.

        Args:
            session_id (str): Session named by the request.

        Returns:
            WorktreeConfinement: Confinement rooted at the session's workdir.

        Raises:
            DesktopRequestError: ``session_not_found`` or ``workspace_unavailable``.
        """
        workdir: Path = await self._workdirs.workdir_of(session_id=session_id)
        return await asyncio.to_thread(WorktreeConfinement, root=workdir)

    def _deadline(self) -> _WalkDeadline:
        """Start the deadline of one walk.

        Returns:
            _WalkDeadline: Deadline started now.
        """
        return _WalkDeadline(clock=self._clock)

    def _stat_one(
        self, *, confinement: WorktreeConfinement, raw_path: str, session_id: str
    ) -> WorkspaceStatItemDAO:
        """Stat one path of a batch, turning its refusal into an error item.

        Args:
            confinement (WorktreeConfinement): The worktree's confinement.
            raw_path (str): Path as asked for.
            session_id (str): Session, for the refusal log.

        Returns:
            WorkspaceStatItemDAO: An ok item with entry and stamp, or an error item.
        """
        try:
            confined: ConfinedPathDAO = _confine(
                confinement=confinement, raw_path=raw_path, must_exist=True, session_id=session_id
            )
            status: os.stat_result = confined.absolute.stat()
        except DesktopRequestError as error:
            return WorkspaceStatItemDAO(path=raw_path, outcome="error", error=error.error)
        except OSError:
            return WorkspaceStatItemDAO(path=raw_path, outcome="error", error=_file_not_found().error)
        return WorkspaceStatItemDAO(
            path=raw_path,
            outcome="ok",
            entry=_entry_from_status(confined=confined, status=status),
            stamp=FileStampDAO(mtime_ns=status.st_mtime_ns, size_bytes=status.st_size),
        )

    def _list_directory_sync(
        self, *, confinement: WorktreeConfinement, payload: WorkspaceListPayloadDAO
    ) -> WorkspaceListResultDAO:
        """Confine and scan one folder. Runs in a worker thread.

        Args:
            confinement (WorktreeConfinement): The worktree's confinement.
            payload (WorkspaceListPayloadDAO): Session and folder.

        Returns:
            WorkspaceListResultDAO: The sorted, bounded entries.

        Raises:
            DesktopRequestError: A confinement code, or ``path_invalid`` for a path that is not a folder.
        """
        folder: ConfinedPathDAO = (
            confinement.root_entry()
            if payload.directory == ""
            else _confine(
                confinement=confinement,
                raw_path=payload.directory,
                must_exist=True,
                session_id=payload.session_id,
            )
        )
        if not folder.absolute.is_dir():
            raise DesktopRequestError(code="path_invalid", message="That path is not a folder.")
        entries, truncated = _scan_folder(folder=folder, deadline=self._deadline())
        entries.sort(key=lambda entry: (entry.kind != "directory", entry.name.casefold(), entry.name))
        return WorkspaceListResultDAO(directory=folder.relative, entries=entries, truncated=truncated)

    def _read_chunk_sync(
        self, *, confinement: WorktreeConfinement, payload: WorkspaceReadPayloadDAO
    ) -> WorkspaceReadResultDAO:
        """Confine the path, then read its version and one chunk from one open handle. Runs in a worker thread.

        Args:
            confinement (WorktreeConfinement): The worktree's confinement.
            payload (WorkspaceReadPayloadDAO): Session, path, offset, chunk size and binary opt-in.

        Returns:
            WorkspaceReadResultDAO: The chunk; empty and last for a binary file unless it opts in.

        Raises:
            DesktopRequestError: A confinement code, or ``not_a_file``.
        """
        confined: ConfinedPathDAO = _confine(
            confinement=confinement, raw_path=payload.path, must_exist=True, session_id=payload.session_id
        )
        if not confined.absolute.is_file():
            raise DesktopRequestError(code="not_a_file", message="That path is a folder, not a file.")
        with confined.absolute.open("rb") as file:
            return read_chunk_from_file(
                file=_OpenBinaryFile(file=file),
                relative_path=confined.relative,
                cache_key=confined.absolute,
                versions=self._versions,
                offset_bytes=payload.offset_bytes,
                max_bytes=payload.max_bytes,
                include_binary=payload.include_binary,
            )

    def _write_sync(
        self,
        *,
        confinement: WorktreeConfinement,
        payload: WorkspaceWritePayloadDAO | WorkspaceCreateFilePayloadDAO,
        commit: WriteCommit = "replace",
    ) -> WorkspaceWriteResultDAO:
        """Validate, confine, check and write one file. Runs in a worker thread.

        Args:
            confinement (WorktreeConfinement): The worktree's confinement.
            payload (WorkspaceWritePayloadDAO): The write request.

        Returns:
            WorkspaceWriteResultDAO: The written file's path and version.

        Raises:
            DesktopRequestError: See :meth:`write_file`.
        """
        if isinstance(payload, WorkspaceCreateFilePayloadDAO):
            if commit != "create_only":
                raise ValueError("New files require a create-only commit.")
            return self._create_file_sync(confinement=confinement, payload=payload)
        data: bytes = _text_bytes_of(content_base64=payload.content_base64)
        confined: ConfinedPathDAO = _confine(
            confinement=confinement,
            raw_path=payload.path,
            must_exist=payload.precondition == "version_matches",
            session_id=payload.session_id,
        )
        if confined.absolute.is_dir():
            raise DesktopRequestError(code="not_a_file", message="That path is a folder, not a file.")

        def ensure_precondition() -> None:
            _ensure_write_precondition(
                target=confined.absolute,
                precondition=payload.precondition,
                expected_version=payload.expected_version,
            )

        ensure_precondition()
        write_text_atomically(
            target=confined.absolute,
            data=data,
            mode=_mode_or_none(path=confined.absolute),
            before_replace=ensure_precondition,
        )
        status: os.stat_result = confined.absolute.stat()
        version: FileVersionDAO = FileVersionDAO(
            mtime_ns=status.st_mtime_ns, size_bytes=status.st_size, sha256=hashlib.sha256(data).hexdigest()
        )
        # The next read must not reuse an older hash for an equal stamp (a coarse-mtime filesystem).
        self._versions.remember(path=confined.absolute, version=version)
        return WorkspaceWriteResultDAO(path=confined.relative, version=version)

    def _create_file_sync(
        self, *, confinement: WorktreeConfinement, payload: WorkspaceCreateFilePayloadDAO
    ) -> WorkspaceWriteResultDAO:
        """Use the bound parent and return a version of the bytes actually committed."""
        try:
            data: bytes = payload.content.encode("utf-8")
        except UnicodeEncodeError as failure:
            raise DesktopRequestError(
                code="invalid_request", message="The file content is not valid UTF-8."
            ) from failure
        if len(data) > EDIT_MAX_BYTES:
            raise DesktopRequestError(code="file_too_large", message="This file is larger than 1 MiB.")
        with _entry_errors(), confinement.bind_entry(raw_path=payload.path, must_exist=False) as entry:
            status = write_text_atomically(
                target=entry.parent_path / entry.name,
                data=data,
                mode=None,
                before_replace=_no_extra_precondition,
                commit="create_only",
                directory=entry.directory,
                renamer=self._renamer,
            )
            assert status is not None  # create-only returns the temp inode's stat, never reopens the name
            version = FileVersionDAO(
                mtime_ns=status.st_mtime_ns,
                size_bytes=status.st_size,
                sha256=hashlib.sha256(data).hexdigest(),
            )
            return WorkspaceWriteResultDAO(path=entry.relative, version=version)


@contextmanager
def _entry_errors() -> Iterator[None]:
    """Translate entry operation failures without logging paths or content."""
    try:
        yield
    except FileExistsError as failure:
        raise DesktopRequestError(
            code="file_exists", message="An entry with that name already exists."
        ) from failure
    except NoReplaceRenameUnsupportedError as failure:
        raise DesktopRequestError(
            code="rename_unsupported", message="This node cannot make that change without replacing entries."
        ) from failure
    except TrashUnavailableError as failure:
        raise DesktopRequestError(code="trash_unavailable", message=failure.reason) from failure
    except OSError as failure:
        log_warning(msg="desktop_workspace_entry_change_failed", errno=failure.errno)
        raise DesktopRequestError(
            code="internal_error", message="The workspace entry could not be changed."
        ) from failure


def _no_extra_precondition() -> None:
    """Rely on the create-only writer's bound-parent name check."""


class _WalkDeadline:
    """The 2 s deadline of one folder scan or index walk, checked every WALK_CLOCK_CHECK_EVERY entries."""

    def __init__(self, *, clock: Callable[[], float]) -> None:
        """Start the deadline now.

        Args:
            clock (Callable[[], float]): Monotonic seconds.
        """
        self._clock: Callable[[], float] = clock
        self._started_at: float = clock()
        self._visited_entries: int = 0

    def is_passed_after_visit(self) -> bool:
        """Count one visited entry and report whether the walk must stop.

        Returns:
            bool: True once the deadline has passed, checked on every WALK_CLOCK_CHECK_EVERY-th entry.
        """
        self._visited_entries += 1
        if self._visited_entries % WALK_CLOCK_CHECK_EVERY != 0:
            return False
        return self._clock() - self._started_at > WALK_DEADLINE_SECONDS


class PositionalFile(Protocol):
    """One open file with a captured stat and reads that do not move a cursor."""

    @property
    def status(self) -> os.stat_result: ...

    def read(self, *, offset: int, size: int) -> bytes: ...


class _OpenBinaryFile:
    """Borrow the worktree's pathname-opened file for positional reads."""

    def __init__(self, *, file: BinaryIO) -> None:
        self._fd: int = file.fileno()
        self.status: os.stat_result = os.fstat(self._fd)

    def read(self, *, offset: int, size: int) -> bytes:
        """Borrow the open fd without changing its position."""
        return os.pread(self._fd, size, offset)


def read_chunk_from_file(
    *,
    file: PositionalFile,
    relative_path: str,
    cache_key: Path,
    versions: FileVersionCache,
    offset_bytes: int,
    max_bytes: int,
    include_binary: bool,
) -> WorkspaceReadResultDAO:
    """Build a versioned chunk from a file the worktree or library caller already opened.

    The caller owns the file. The relative path is for display; only the cache
    key identifies the file to the version cache.
    """
    stamp = FileStampDAO(mtime_ns=file.status.st_mtime_ns, size_bytes=file.status.st_size)
    head: bytes = file.read(offset=0, size=LINE_ENDING_SNIFF_BYTES)
    version: FileVersionDAO = versions.version_of(path=cache_key, stamp=stamp, file=file)
    is_binary: bool = b"\x00" in head[:BINARY_SNIFF_BYTES]
    readable_bytes: int = min(stamp.size_bytes, OPEN_MAX_BYTES)
    omit_binary: bool = is_binary and not include_binary
    chunk_size: int = 0 if omit_binary else max(0, min(max_bytes, readable_bytes - offset_bytes))
    chunk: bytes = file.read(offset=offset_bytes, size=chunk_size) if chunk_size else b""
    return WorkspaceReadResultDAO(
        path=relative_path,
        version=version,
        total_bytes=stamp.size_bytes,
        offset_bytes=offset_bytes,
        chunk_base64=base64.b64encode(chunk).decode("ascii"),
        is_last=omit_binary or offset_bytes + len(chunk) >= readable_bytes,
        is_binary=is_binary,
        read_only_reason=_read_only_reason(is_binary=is_binary, size_bytes=stamp.size_bytes),
        line_ending="none" if is_binary else _line_ending_of(head=head),
    )


class FileVersionCache:
    """Remembers the hash of the last few files read, keyed by path and valid while the stamp is unchanged."""

    def __init__(self) -> None:
        """Start empty."""
        self._entries: OrderedDict[Path, FileVersionDAO] = OrderedDict()

    def version_of(self, *, path: Path, stamp: FileStampDAO, file: PositionalFile) -> FileVersionDAO:
        """Return the file's version, hashing its first ``min(size, 5 MiB)`` bytes unless the stamp is unchanged.

        Args:
            path (Path): Resolved file path, the cache key.
            stamp (FileStampDAO): Stamp of the open handle.
            file (PositionalFile): Open handle; read from the start when hashing.

        Returns:
            FileVersionDAO: Stamp plus hash.
        """
        cached: Optional[FileVersionDAO] = self._entries.get(path)
        if (
            cached is not None
            and FileStampDAO(mtime_ns=cached.mtime_ns, size_bytes=cached.size_bytes) == stamp
        ):
            self._entries.move_to_end(path)
            return cached
        version: FileVersionDAO = FileVersionDAO(
            mtime_ns=stamp.mtime_ns, size_bytes=stamp.size_bytes, sha256=_sha256_of_prefix(file=file)
        )
        self.remember(path=path, version=version)
        return version

    def remember(self, *, path: Path, version: FileVersionDAO) -> None:
        """Store the version of bytes the helper just wrote, replacing any older hash of that path.

        Args:
            path (Path): Resolved file path, the cache key.
            version (FileVersionDAO): Stamp of the written file and the hash of the bytes written.
        """
        self._entries[path] = version
        self._entries.move_to_end(path)
        while len(self._entries) > VERSION_CACHE_ENTRIES:
            self._entries.popitem(last=False)


def _confine(
    *, confinement: WorktreeConfinement, raw_path: str, must_exist: bool, session_id: str
) -> ConfinedPathDAO:
    """Confine one path, logging a refused escape or malformed path (never the path itself).

    Args:
        confinement (WorktreeConfinement): The worktree's confinement.
        raw_path (str): Path as received.
        must_exist (bool): Whether the path must exist.
        session_id (str): Session, for the log.

    Returns:
        ConfinedPathDAO: The confined path.

    Raises:
        DesktopRequestError: The confinement's refusal.
    """
    try:
        return confinement.resolve_inside(raw_path=raw_path, must_exist=must_exist)
    except DesktopRequestError as refusal:
        if refusal.error.code in _REFUSAL_CODES:
            log_warning(
                msg="desktop_workspace_path_refused", session_id=session_id, reason=refusal.error.code
            )
        raise


def _scan_folder(*, folder: ConfinedPathDAO, deadline: _WalkDeadline) -> tuple[list[WorkspaceEntryDAO], bool]:
    """Read the visible entries of one folder, up to LIST_MAX_ENTRIES or the deadline.

    Args:
        folder (ConfinedPathDAO): A confined folder.
        deadline (_WalkDeadline): The scan's deadline.

    Returns:
        tuple[list[WorkspaceEntryDAO], bool]: Unsorted entries, and whether a limit stopped the scan.
    """
    ignore: GitignoreFilter = GitignoreFilter.load_for(search_root=folder.absolute)
    entries: list[WorkspaceEntryDAO] = []
    with os.scandir(folder.absolute) as scan:
        for item in scan:
            if deadline.is_passed_after_visit():
                return entries, True
            entry: Optional[WorkspaceEntryDAO] = _visible_entry(
                item=item, parent=folder.relative, ignore=ignore
            )
            if entry is None:
                continue
            if len(entries) == LIST_MAX_ENTRIES:
                return entries, True
            entries.append(entry)
    return entries, False


def _visible_entry(
    *, item: os.DirEntry[str], parent: str, ignore: GitignoreFilter
) -> Optional[WorkspaceEntryDAO]:
    """Describe one folder entry, or return None when it is ``.git`` or gitignored.

    Args:
        item (os.DirEntry[str]): Entry from ``os.scandir``.
        parent (str): Posix path of its folder relative to the root.
        ignore (GitignoreFilter): The folder's gitignore rules.

    Returns:
        Optional[WorkspaceEntryDAO]: The entry, or None when hidden.
    """
    if item.name == _GIT_FOLDER_NAME or is_reserved_entry_name(name=item.name):
        return None
    is_directory: bool = item.is_dir()
    if ignore.is_ignored(Path(item.path), is_directory=is_directory):
        return None
    return WorkspaceEntryDAO(
        name=item.name,
        path=_joined(parent=parent, name=item.name),
        kind="directory" if is_directory else "file",
        size_bytes=None if is_directory else _size_or_none(item=item),
        is_symlink=item.is_symlink(),
    )


def _index_files(*, root: Path, deadline: _WalkDeadline) -> WorkspaceFileIndexDAO:
    """Walk the worktree for the quick-open index. Runs in a worker thread.

    Args:
        root (Path): Resolved worktree root.
        deadline (_WalkDeadline): The walk's deadline.

    Returns:
        WorkspaceFileIndexDAO: Sorted paths, and whether a limit stopped the walk.
    """
    paths: list[str] = []
    encoded_bytes: int = _JSON_ARRAY_BRACKETS_BYTES
    pending_folders: list[tuple[Path, str]] = [(root, "")]
    while pending_folders:
        folder, folder_relative = pending_folders.pop()
        ignore: GitignoreFilter = GitignoreFilter.load_for(search_root=folder)
        try:
            items: list[os.DirEntry[str]] = list(os.scandir(folder))
        except OSError:
            continue
        for item in items:
            if deadline.is_passed_after_visit():
                return WorkspaceFileIndexDAO(paths=sorted(paths), truncated=True)
            relative: str = _joined(parent=folder_relative, name=item.name)
            if (
                item.name == _GIT_FOLDER_NAME
                or is_reserved_entry_name(name=item.name)
                or item.is_symlink()
                and item.is_dir()
            ):
                continue
            if item.is_dir(follow_symlinks=False):
                if not ignore.is_ignored(Path(item.path), is_directory=True):
                    pending_folders.append((Path(item.path), relative))
                continue
            if ignore.is_ignored(Path(item.path)):
                continue
            path_cost: int = len(json.dumps(relative)) + 1
            if len(paths) == FILE_INDEX_MAX_PATHS or encoded_bytes + path_cost > FILE_INDEX_MAX_BYTES:
                return WorkspaceFileIndexDAO(paths=sorted(paths), truncated=True)
            paths.append(relative)
            encoded_bytes += path_cost
    return WorkspaceFileIndexDAO(paths=sorted(paths), truncated=False)


def _entry_from_status(*, confined: ConfinedPathDAO, status: os.stat_result) -> WorkspaceEntryDAO:
    """Describe a confined path from its stat result.

    Args:
        confined (ConfinedPathDAO): The confined path.
        status (os.stat_result): Its stat, symlinks followed.

    Returns:
        WorkspaceEntryDAO: The entry.
    """
    is_directory: bool = stat_mode.S_ISDIR(status.st_mode)
    return WorkspaceEntryDAO(
        name=confined.absolute.name,
        path=confined.relative,
        kind="directory" if is_directory else "file",
        size_bytes=None if is_directory else status.st_size,
        is_symlink=confined.is_symlink,
    )


def _sha256_of_prefix(*, file: PositionalFile) -> str:
    """Hash the first OPEN_MAX_BYTES of an open file.

    Args:
        file (PositionalFile): Open handle; read from the start.

    Returns:
        str: Hex sha256.
    """
    digest = hashlib.sha256()
    offset: int = 0
    while offset < OPEN_MAX_BYTES:
        block: bytes = file.read(offset=offset, size=min(_HASH_BLOCK_BYTES, OPEN_MAX_BYTES - offset))
        if not block:
            break
        digest.update(block)
        offset += len(block)
    return digest.hexdigest()


def _read_only_reason(*, is_binary: bool, size_bytes: int) -> Optional[ReadOnlyReason]:
    """Return why a file opens read-only, as far as the helper can tell.

    Args:
        is_binary (bool): Whether the file is binary.
        size_bytes (int): Whole file size.

    Returns:
        Optional[ReadOnlyReason]: The reason, or None for an editable file.
    """
    if is_binary:
        return "binary"
    if size_bytes > OPEN_MAX_BYTES:
        return "truncated_at_open_limit"
    if size_bytes > EDIT_MAX_BYTES:
        return "over_edit_limit"
    return None


def _line_ending_of(*, head: bytes) -> LineEnding:
    """Classify the line breaks of a file's first 64 KiB.

    Args:
        head (bytes): The prefix.

    Returns:
        LineEnding: ``lf``, ``crlf``, ``mixed`` or ``none``.
    """
    crlf_count: int = head.count(b"\r\n")
    lf_only_count: int = head.count(b"\n") - crlf_count
    if crlf_count and lf_only_count:
        return "mixed"
    if crlf_count:
        return "crlf"
    return "lf" if lf_only_count else "none"


def _joined(*, parent: str, name: str) -> str:
    """Join a folder's relative posix path and an entry name.

    Args:
        parent (str): Folder path ('' for the root).
        name (str): Entry name.

    Returns:
        str: The entry's relative posix path.
    """
    return f"{parent}/{name}" if parent else name


def _size_or_none(*, item: os.DirEntry[str]) -> Optional[int]:
    """Return a file entry's size, or None when it cannot be stat'ed (for example a broken symlink).

    Args:
        item (os.DirEntry[str]): The entry.

    Returns:
        Optional[int]: Size in bytes, or None.
    """
    try:
        return item.stat().st_size
    except OSError:
        return None


def _file_not_found() -> DesktopRequestError:
    """Build the error for a path that vanished between confinement and stat.

    Returns:
        DesktopRequestError: ``file_not_found``.
    """
    return DesktopRequestError(code="file_not_found", message="File not found.")


def _text_bytes_of(*, content_base64: str) -> bytes:
    """Decode a write's content and check that the editor may write it.

    Args:
        content_base64 (str): The whole file, base64.

    Returns:
        bytes: The UTF-8 bytes to write.

    Raises:
        DesktopRequestError: ``invalid_request`` for bad base64; ``file_too_large`` over EDIT_MAX_BYTES;
            ``file_read_only`` when the bytes are not UTF-8 (the editor only writes text it decoded).
    """
    try:
        data: bytes = base64.b64decode(content_base64, validate=True)
    except binascii.Error as error:
        raise DesktopRequestError(
            code="invalid_request", message="The file content is not valid base64."
        ) from error
    if len(data) > EDIT_MAX_BYTES:
        raise DesktopRequestError(
            code="file_too_large", message="This file is now larger than 1 MiB and can't be saved here."
        )
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DesktopRequestError(code="file_read_only", message="This file can't be saved here.") from error
    return data


def _ensure_write_precondition(
    *, target: Path, precondition: WritePrecondition, expected_version: Optional[FileVersionDAO]
) -> None:
    """Refuse a write whose precondition no longer holds.

    Args:
        target (Path): Resolved target path.
        precondition (WritePrecondition): What the write requires.
        expected_version (Optional[FileVersionDAO]): The version a ``version_matches`` write replaces.

    Raises:
        DesktopRequestError: ``file_changed``.
    """
    if precondition == "must_not_exist":
        if target.exists():
            raise _file_changed()
        return
    if expected_version is None or _sha256_of_edit_prefix(target=target) != expected_version.sha256:
        raise _file_changed()


def _sha256_of_edit_prefix(*, target: Path) -> Optional[str]:
    """Hash at most EDIT_MAX_BYTES + 1 bytes of a file: enough to tell any editable version apart, and bounded.

    Args:
        target (Path): The file.

    Returns:
        Optional[str]: Hex sha256, or None when the file is gone.
    """
    try:
        with target.open("rb") as file:
            return hashlib.sha256(file.read(EDIT_MAX_BYTES + 1)).hexdigest()
    except FileNotFoundError:
        return None


def _mode_or_none(*, path: Path) -> Optional[int]:
    """Return a file's permission bits, or None when it does not exist (a new file).

    Args:
        path (Path): The file.

    Returns:
        Optional[int]: Permission bits, or None.
    """
    try:
        return stat_mode.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return None


def _file_changed() -> DesktopRequestError:
    """Build the error for a write whose precondition failed.

    Returns:
        DesktopRequestError: ``file_changed``.
    """
    return DesktopRequestError(code="file_changed", message="The file changed on disk after it was opened.")
