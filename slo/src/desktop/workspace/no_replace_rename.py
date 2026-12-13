"""Kernel-enforced rename without replacement on the platforms that provide it."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from typing import Protocol

from src.utils.directory_handle import DirectoryHandle, ensure_component

_UNSUPPORTED = frozenset({errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})


class NoReplaceRenameUnsupportedError(OSError):
    """The platform or filesystem cannot guarantee a no-replace rename."""


class RenameCall(Protocol):
    """One platform rename, returning zero on success and errno otherwise."""

    def __call__(self, *, source_fd: int, source_name: bytes, target_fd: int, target_name: bytes) -> int:
        """Attempt an exclusive rename between the two held directories.

        Args:
            source_fd (int): Descriptor of the source folder.
            source_name (bytes): Source entry name.
            target_fd (int): Descriptor of the destination folder.
            target_name (bytes): Destination entry name.

        Returns:
            int: Zero on success, otherwise the errno.
        """
        ...


def _libc_call_for(*, platform: str) -> RenameCall | None:
    """Find the native exclusive rename, or fail closed when it is unavailable."""
    if platform == "darwin":
        symbol, flags = "renameatx_np", 0x4  # RENAME_EXCL
    elif platform.startswith("linux"):
        symbol, flags = "renameat2", 1  # RENAME_NOREPLACE
    else:
        return None
    try:
        native = getattr(ctypes.CDLL(None, use_errno=True), symbol)
        native.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        native.restype = ctypes.c_int
    except (AttributeError, OSError):
        return None

    def rename(*, source_fd: int, source_name: bytes, target_fd: int, target_name: bytes) -> int:
        """Convert libc's failure return into an errno local to this thread."""
        return 0 if native(source_fd, source_name, target_fd, target_name, flags) == 0 else ctypes.get_errno()

    return rename


class NoReplaceRenamer:
    """Rename through held parents, with destination exclusion decided by the kernel."""

    def __init__(self, *, platform: str = sys.platform, call: RenameCall | None = None) -> None:
        """Select the native primitive unless a call is injected for testing.

        Args:
            platform (str): Platform name used to pick the libc primitive.
            call (RenameCall | None): Injected rename call; the native one when None.
        """
        self._call: RenameCall | None = call if call is not None else _libc_call_for(platform=platform)

    def rename(
        self,
        *,
        source_directory: DirectoryHandle,
        source_name: str,
        target_directory: DirectoryHandle,
        target_name: str,
    ) -> None:
        """Move one entry or raise without replacing anything.

        Args:
            source_directory (DirectoryHandle): Held folder containing the entry.
            source_name (str): Single-component name of the entry.
            target_directory (DirectoryHandle): Held destination folder.
            target_name (str): Single-component destination name.

        Raises:
            ValueError: A name is not a single component.
            FileExistsError: The destination already exists.
            NoReplaceRenameUnsupportedError: Exclusive rename is unavailable.
            OSError: The kernel refused the move for another reason.
        """
        ensure_component(name=source_name)
        ensure_component(name=target_name)
        if self._call is None:
            raise NoReplaceRenameUnsupportedError(errno.ENOSYS, "Exclusive rename is unavailable.")
        failure: int = self._call(
            source_fd=source_directory.fileno(),
            source_name=os.fsencode(source_name),
            target_fd=target_directory.fileno(),
            target_name=os.fsencode(target_name),
        )
        if failure in _UNSUPPORTED:
            raise NoReplaceRenameUnsupportedError(failure, "Exclusive rename is unavailable.")
        if failure:
            raise OSError(failure, os.strerror(failure))
