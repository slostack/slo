"""Bounded read-only snapshots under the node account's filesystem permissions."""

from __future__ import annotations

import asyncio
import errno
import os
import stat
from pathlib import Path

from src.desktop.protocol import DesktopErrorCode, DesktopRequestError, NodeFileReadPayloadDAO
from src.desktop.workspace.dao import WorkspaceReadResultDAO
from src.desktop.workspace.limits import OPEN_MAX_BYTES, PATH_MAX_CHARS
from src.desktop.workspace.service import FileVersionCache, read_chunk_from_file
from src.utils.directory_handle import DirectoryHandle, NotARegularFileError, OpenRegularFile

_REFUSAL_MESSAGES: dict[DesktopErrorCode, str] = {
    "file_not_found": "File not found.",
    "not_a_file": "That path is not a regular file.",
    "file_permission_denied": "Permission denied.",
    "file_too_large": "File is larger than 5 MiB.",
    "path_invalid": "That path is not available.",
    "file_changed": "The file changed while it was being read. Try again.",
    "internal_error": "The file could not be read.",
}


class NodeFileReader:
    """Read regular files without worktree confinement or a write capability."""

    def __init__(self) -> None:
        """Keep only the bounded file-version cache between serial helper requests."""
        self._versions: FileVersionCache = FileVersionCache()

    async def read_chunk(self, *, payload: NodeFileReadPayloadDAO) -> WorkspaceReadResultDAO:
        """Read one chunk without blocking the helper event loop.

        The helper calls after validating the wire payload. The worker closes all
        descriptors before it finishes, even if the caller stops waiting.

        Args:
            payload (NodeFileReadPayloadDAO): Absolute path on the node and byte bounds.

        Returns:
            WorkspaceReadResultDAO: A chunk and its version, with a canonical absolute path.

        Raises:
            DesktopRequestError: The path or filesystem refused the read, or the file changed.
        """
        return await asyncio.to_thread(self._read_chunk_sync, payload=payload)

    def _read_chunk_sync(self, *, payload: NodeFileReadPayloadDAO) -> WorkspaceReadResultDAO:
        """Resolve once, then read through held descriptors and keep OS errors off the wire."""
        try:
            canonical_path: Path = self._resolve_path(absolute_path=payload.absolute_path)
            with (
                self._open_parent(canonical_path=canonical_path) as parent,
                self._open_file(parent=parent, name=canonical_path.name) as file,
            ):
                return self._read_unchanged_chunk(file=file, canonical_path=canonical_path, payload=payload)
        except PermissionError:
            raise self._refusal(code="file_permission_denied") from None
        except OSError:
            raise self._refusal(code="internal_error") from None

    @classmethod
    def _resolve_path(cls, *, absolute_path: str) -> Path:
        """Resolve aliases with realpath semantics and refuse canonical names that cannot go on the wire."""
        try:
            canonical_path: Path = Path(absolute_path).resolve(strict=True)
            canonical_name: str = str(canonical_path)
            # Filesystem names with surrogate escapes cannot go on the wire.
            canonical_name.encode("utf-8")
        except (FileNotFoundError, NotADirectoryError):
            raise cls._refusal(code="file_not_found") from None
        except (RuntimeError, ValueError):
            # Path.resolve reports symlink loops as RuntimeError in Python 3.11.
            raise cls._refusal(code="path_invalid") from None
        except OSError as error:
            if error.errno in {errno.ELOOP, errno.ENAMETOOLONG}:
                raise cls._refusal(code="path_invalid") from None
            raise
        if (
            canonical_path.anchor != "/"
            or ".." in canonical_path.parts
            or len(canonical_name) > PATH_MAX_CHARS
            or any(ord(character) < 32 or ord(character) == 127 for character in canonical_name)
        ):
            raise cls._refusal(code="path_invalid")
        if not canonical_path.name:
            raise cls._refusal(code="not_a_file")
        return canonical_path

    @classmethod
    def _open_parent(cls, *, canonical_path: Path) -> DirectoryHandle:
        """Hold the parent without following links a second time; the caller closes it."""
        try:
            return DirectoryHandle.open_walked(path=canonical_path.parent, access="search")
        except PermissionError:
            raise
        except OSError:
            raise cls._refusal(code="file_changed") from None

    @classmethod
    def _open_file(cls, *, parent: DirectoryHandle, name: str) -> OpenRegularFile:
        """Refuse non-regular entries before open; the caller owns the opened descriptor."""
        entry_status: os.stat_result | None = parent.entry_status(name=name)
        if entry_status is None:
            raise cls._refusal(code="file_not_found")
        if stat.S_ISLNK(entry_status.st_mode):
            raise cls._refusal(code="file_changed")  # Strict resolution already removed links.
        if not stat.S_ISREG(entry_status.st_mode):
            raise cls._refusal(code="not_a_file")
        try:
            file: OpenRegularFile = parent.open_regular_file(name=name)
        except NotARegularFileError:
            raise cls._refusal(code="file_changed") from None
        except OSError as error:
            # A replacement socket can fail at open, before the helper can fstat it.
            if error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENXIO, errno.EOPNOTSUPP}:
                raise cls._refusal(code="file_changed") from None
            raise
        if not os.path.samestat(entry_status, file.status):
            file.close()
            raise cls._refusal(code="file_changed")
        return file

    def _read_unchanged_chunk(
        self, *, file: OpenRegularFile, canonical_path: Path, payload: NodeFileReadPayloadDAO
    ) -> WorkspaceReadResultDAO:
        """Build a chunk only if the verified descriptor stays within the cap and keeps its stamp."""
        initial_status: os.stat_result = file.status
        self._ensure_size_within_cap(status=initial_status)
        chunk: WorkspaceReadResultDAO = read_chunk_from_file(
            file=file,
            relative_path=str(canonical_path),
            cache_key=canonical_path,
            versions=self._versions,
            offset_bytes=payload.offset_bytes,
            max_bytes=payload.max_bytes,
            include_binary=False,
        )
        final_status: os.stat_result = os.fstat(file.fileno())
        self._ensure_size_within_cap(status=final_status)
        if (final_status.st_size, final_status.st_mtime_ns) != (
            initial_status.st_size,
            initial_status.st_mtime_ns,
        ):
            raise self._refusal(code="file_changed")
        return chunk

    @classmethod
    def _ensure_size_within_cap(cls, *, status: os.stat_result) -> None:
        """Refuse files larger than the open limit instead of returning a prefix."""
        if status.st_size > OPEN_MAX_BYTES:
            raise cls._refusal(code="file_too_large")

    @staticmethod
    def _refusal(*, code: DesktopErrorCode) -> DesktopRequestError:
        """Build a refusal that carries neither the path nor the filesystem's error text."""
        return DesktopRequestError(code=code, message=_REFUSAL_MESSAGES[code])
