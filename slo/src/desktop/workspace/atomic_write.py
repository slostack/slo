"""Atomic file replacement for the desktop editor's save (114.a.5 §6.3.4).

A save either replaces the whole file or leaves it byte-identical: the bytes go to a temp file in the target's own
folder (so the rename never crosses a filesystem), are flushed to disk, and only then renamed over the target.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Optional

__all__ = ["NEW_FILE_MODE", "write_text_atomically"]

NEW_FILE_MODE: int = 0o644
"""Mode of a file the editor creates; ``mkstemp`` alone would leave it 0o600."""
_TEMP_PREFIX: str = ".slo-save-"


def write_text_atomically(
    *,
    target: Path,
    data: bytes,
    mode: Optional[int],
    before_replace: Callable[[], None],
    fsync: Callable[[int], None] = os.fsync,
    replace: Callable[[Path, Path], None] = os.replace,
) -> None:
    """Replace ``target`` with ``data``, whole or not at all.

    Steps: ``mkstemp`` beside the target, write every byte, set the mode, ``fsync``, close, call
    ``before_replace`` (the caller's precondition re-check, run as late as possible), ``os.replace`` onto the
    target, then ``fsync`` the folder (best effort). Any failure, including an interrupt, removes the temp file and
    re-raises, so the original stays untouched.

    Args:
        target (Path): The resolved path to replace. A caller passes the confined, resolved path, so a symlink
            inside the worktree is followed and the link itself survives.
        data (bytes): The new content.
        mode (Optional[int]): Permission bits to keep (the target's), or None for a new file (0o644).
        before_replace (Callable[[], None]): Re-checks the write's precondition right before the rename; raises
            to abort (``DesktopRequestError(file_changed)``).
        fsync (Callable[[int], None], optional): Flushes a descriptor. A seam for tests.
        replace (Callable[[Path, Path], None], optional): Renames over the target. A seam for tests.

    Raises:
        DesktopRequestError: Whatever ``before_replace`` raises.
        OSError: A failed write, flush or rename.
    """
    descriptor, temp_name = tempfile.mkstemp(prefix=_TEMP_PREFIX, dir=target.parent)
    temp_path: Path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as temp_file:
            temp_file.write(data)
            temp_file.flush()
            os.fchmod(temp_file.fileno(), NEW_FILE_MODE if mode is None else mode)
            fsync(temp_file.fileno())
        before_replace()
        replace(temp_path, target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    _sync_folder(folder=target.parent)


def _sync_folder(*, folder: Path) -> None:
    """Flush a folder entry so the rename survives a power cut. Best effort: some filesystems refuse it.

    Args:
        folder (Path): The target's folder.
    """
    try:
        folder_descriptor: int = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(folder_descriptor)
    except OSError:
        pass
    finally:
        os.close(folder_descriptor)
