"""Owned filesystem descriptors for no-follow walks and relative operations."""

from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path
from types import TracebackType
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict

DirectoryAccess = Literal["list", "search"]
_WALK_CHANGED = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP})
_DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class FileIdentityDAO(BaseModel):
    """Identity of a filesystem object independent of its name."""

    model_config = ConfigDict(frozen=True)
    device: int
    inode: int

    @classmethod
    def of(cls, *, status: os.stat_result) -> Self:
        """Extract device and inode from a stat result.

        Args:
            status (os.stat_result): Status of the object to identify.

        Returns:
            Self: The device and inode pair.
        """
        return cls(device=status.st_dev, inode=status.st_ino)


class DirectoryChangedError(OSError):
    """A no-follow walk encountered a missing folder, non-folder or link."""


class NotARegularFileError(OSError):
    """The opened object was not a regular file; no bytes were read."""


def ensure_component(*, name: str) -> None:
    """Reject names that cannot denote exactly one child of a held folder.

    Args:
        name (str): Candidate entry name.

    Raises:
        ValueError: The name is empty, ``.``, ``..`` or contains ``/`` or NUL.
    """
    if name in {"", ".", ".."} or "/" in name or "\x00" in name:
        raise ValueError("Expected a single directory entry name.")


class _OwnedDescriptor:
    """Close each owned descriptor at most once, including on context exit."""

    def __init__(self, *, fd: int) -> None:
        """Take ownership of the open descriptor.

        Args:
            fd (int): An open directory descriptor; this handle closes it.
        """
        self._fd: int = fd

    def fileno(self) -> int:
        """Borrow the descriptor without transferring ownership.

        Returns:
            int: The open descriptor; the owner still closes it.

        Raises:
            ValueError: The descriptor was already closed.
        """
        if self._fd < 0:
            raise ValueError("The descriptor is closed.")
        return self._fd

    def close(self) -> None:
        """Release the descriptor if still owned."""
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            os.close(fd)

    def __enter__(self) -> Self:
        """Borrow this owner until context exit."""
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        """Release the descriptor without suppressing the context's error."""
        self.close()


class OpenRegularFile(_OwnedDescriptor):
    """A regular file verified by fstat before any content is read."""

    def __init__(self, *, fd: int, status: os.stat_result) -> None:
        """Take the verified descriptor and its initial stat result.

        Args:
            fd (int): An open, verified file descriptor; this handle closes it.
            status (os.stat_result): The stat result taken when the descriptor was verified.
        """
        super().__init__(fd=fd)
        self.status: os.stat_result = status

    def read(self, *, offset: int, size: int) -> bytes:
        """Read up to size bytes at offset without changing the file position.

        Args:
            offset (int): Byte offset to read from.
            size (int): Maximum number of bytes to read.

        Returns:
            bytes: The bytes read; shorter than size at end of file.

        Raises:
            ValueError: The descriptor is already closed.
            OSError: The read failed.
        """
        return os.pread(self.fileno(), size, offset)


class DirectoryHandle(_OwnedDescriptor):
    """Pin a directory so child operations never re-resolve its path."""

    @classmethod
    def open_walked(cls, *, path: Path, access: DirectoryAccess = "list") -> Self:
        """Walk an absolute, resolved path from `/` without following links.

        The caller supplies the resolved spelling. A link at walk time means
        the directory changed, not that the walk should resolve it again.

        Args:
            path (Path): Absolute path with no ``..`` component.
            access (DirectoryAccess): ``list`` to read the final folder, ``search`` to traverse it only.

        Returns:
            Self: A handle on the final folder; the caller closes it.

        Raises:
            ValueError: The path is relative or contains ``..``.
            DirectoryChangedError: A component is missing, not a folder or a link.
            OSError: The kernel refused to open a component, for example for permission.
        """
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("Expected an absolute, resolved directory path.")
        parts: tuple[str, ...] = path.parts[1:]
        root: Self = cls(fd=_open_directory(name="/", access="search" if parts else access))
        if not parts:
            return root
        with root:
            return root.open_directory(parts=parts, access=access)

    def open_directory(self, *, parts: tuple[str, ...], access: DirectoryAccess = "list") -> Self:
        """Open a child by walking one component at a time; keep this handle open.

        Args:
            parts (tuple[str, ...]): One or more single-component names below this folder.
            access (DirectoryAccess): ``list`` to read the final folder, ``search`` to traverse it only.

        Returns:
            Self: A new handle on the final folder; the caller closes it.

        Raises:
            ValueError: No component was given or a component is not a single name.
            DirectoryChangedError: A component is missing, not a folder or a link.
            OSError: The kernel refused to open a component, for example for permission.
        """
        if not parts:
            raise ValueError("Expected at least one directory component.")
        for part in parts:
            ensure_component(name=part)
        child: int | None = None
        try:
            for index, part in enumerate(parts):
                next_fd: int = _open_directory(
                    name=part,
                    access=access if index == len(parts) - 1 else "search",
                    parent=self.fileno() if child is None else child,
                )
                previous, child = child, next_fd
                if previous is not None:
                    os.close(previous)
            assert child is not None  # A non-empty walk either opened its final component or raised.
            result = type(self)(fd=child)
            child = None
            return result
        finally:
            if child is not None:
                os.close(child)

    def status(self) -> os.stat_result:
        """Stat the held folder, even if its path has been renamed.

        Returns:
            os.stat_result: The folder's current status.
        """
        return os.fstat(self.fileno())

    def identity(self) -> FileIdentityDAO:
        """Identify the held folder by its device and inode.

        Returns:
            FileIdentityDAO: The folder's identity.
        """
        return FileIdentityDAO.of(status=self.status())

    def entry_status(self, *, name: str) -> os.stat_result | None:
        """Stat the named entry without following a link; return None if absent.

        Args:
            name (str): Single-component name of the child.

        Returns:
            os.stat_result | None: The child's own status, or None when it does not exist.

        Raises:
            ValueError: The name is not a single component.
            OSError: The stat failed for a reason other than absence.
        """
        ensure_component(name=name)
        try:
            return os.stat(name, dir_fd=self.fileno(), follow_symlinks=False)
        except FileNotFoundError:
            return None

    def open_regular_file(self, *, name: str) -> OpenRegularFile:
        """Open a regular child without following links or blocking on a FIFO.

        Args:
            name (str): Single-component name of the child.

        Returns:
            OpenRegularFile: The verified descriptor; the caller closes it.

        Raises:
            ValueError: The name is not a single component.
            NotARegularFileError: The child is not a regular file; nothing was read.
            OSError: The open failed, including ``ELOOP`` for a link and ``ENOENT`` for an absent child.
        """
        ensure_component(name=name)
        fd: int = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self.fileno()
        )
        try:
            status: os.stat_result = os.fstat(fd)
            if not stat.S_ISREG(status.st_mode):
                raise NotARegularFileError("That entry is not a regular file.")
            return OpenRegularFile(fd=fd, status=status)
        except BaseException:
            os.close(fd)
            raise

    def create_exclusive_file(self, *, name: str, mode: int) -> int:
        """Create a new child file; the caller owns its writable descriptor.

        Args:
            name (str): Single-component name of the new file.
            mode (int): Permission bits for the new file.

        Returns:
            int: A writable descriptor the caller must close.

        Raises:
            ValueError: The name is not a single component.
            FileExistsError: An entry with that name already exists.
            OSError: The create failed.
        """
        ensure_component(name=name)
        return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=self.fileno())

    def make_directory(self, *, name: str, mode: int = 0o777) -> None:
        """Create a child folder, refusing any existing entry of that name.

        Args:
            name (str): Single-component name of the new folder.
            mode (int): Permission bits for the new folder.

        Raises:
            ValueError: The name is not a single component.
            FileExistsError: An entry with that name already exists.
            OSError: The create failed.
        """
        ensure_component(name=name)
        os.mkdir(name, mode=mode, dir_fd=self.fileno())

    def remove_file(self, *, name: str) -> None:
        """Unlink a child without following links or removing a directory.

        Args:
            name (str): Single-component name of the child.

        Raises:
            ValueError: The name is not a single component.
            FileNotFoundError: The child does not exist.
            OSError: The unlink failed, including for a directory.
        """
        ensure_component(name=name)
        os.unlink(name, dir_fd=self.fileno())

    def duplicate(self) -> Self:
        """Give another owner an independently closeable handle to this folder.

        Returns:
            Self: A new handle on the same folder; the caller closes it.

        Raises:
            OSError: The descriptor could not be duplicated.
        """
        return type(self)(fd=os.dup(self.fileno()))


def _open_directory(*, name: str, access: DirectoryAccess, parent: int | None = None) -> int:
    """Open one no-follow component and distinguish changed paths from permission failures."""
    # Darwin's O_SEARCH is not exposed by all Python builds (Darwin fcntl.h).
    search: int = getattr(
        os, "O_SEARCH", 0x40000000 if sys.platform == "darwin" else getattr(os, "O_PATH", 0)
    )
    try:
        return os.open(
            name, _DIRECTORY_FLAGS | (search if access == "search" else os.O_RDONLY), dir_fd=parent
        )
    except OSError as error:
        if error.errno in _WALK_CHANGED:
            raise DirectoryChangedError(error.errno, "The directory changed.") from error
        raise
