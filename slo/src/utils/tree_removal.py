"""Directory-tree removal that never follows a symlink."""

from __future__ import annotations

import os
import stat
from pathlib import Path

__all__ = ["remove_tree_without_following_links"]


def remove_tree_without_following_links(*, root: Path) -> None:
    """Remove one directory tree bottom-up without ever following a symlink.

    Every descent opens the child directory relative to its parent's descriptor with
    ``O_NOFOLLOW``, and every entry is removed with ``unlinkat``/``rmdir`` relative to it.
    A symlink planted anywhere inside the tree is unlinked, never traversed, so nothing outside
    ``root`` can be deleted through it.

    Args:
        root (Path): Tree to remove. A missing root is a no-op; a symlinked root raises.

    Raises:
        OSError: When ``root`` is a symlink or not a directory (ELOOP / ENOTDIR).
    """

    def remove_under(*, directory_fd: int) -> None:
        """Empty one opened directory, recursing into real subdirectories only.

        Args:
            directory_fd (int): Descriptor of the directory to empty; the caller closes it.
        """
        entries: list[os.DirEntry[str]]
        with os.scandir(directory_fd) as iterator:
            entries = list(iterator)
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                os.unlink(entry.name, dir_fd=directory_fd)
                continue
            child_fd: int = os.open(
                entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd
            )
            try:
                remove_under(directory_fd=child_fd)
            finally:
                os.close(child_fd)
            os.rmdir(entry.name, dir_fd=directory_fd)

    root_fd: int = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
            raise NotADirectoryError(root)
        remove_under(directory_fd=root_fd)
    finally:
        os.close(root_fd)
    os.rmdir(root)
