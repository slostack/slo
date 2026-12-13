"""Atomic file replacement for the desktop editor's save (114.a.5 §6.3.4).

A save either replaces the whole file or leaves it byte-identical: the bytes go to a temp file in the target's own
folder (so the rename never crosses a filesystem), are flushed to disk, and only then renamed over the target.
"""

from __future__ import annotations

import errno
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Optional
from uuid import uuid4

from config.logger import log_warning
from src.desktop.workspace.no_replace_rename import NoReplaceRenamer, NoReplaceRenameUnsupportedError
from src.utils.directory_handle import DirectoryHandle

__all__ = ["NEW_FILE_MODE", "write_text_atomically"]

NEW_FILE_MODE: int = 0o644
"""Mode of a file the editor creates; ``mkstemp`` alone would leave it 0o600."""
_TEMP_PREFIX: str = ".slo-save-"
WriteCommit = Literal["replace", "create_only"]
_LINK_UNSUPPORTED = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK})


def write_text_atomically(
    *,
    target: Path,
    data: bytes,
    mode: Optional[int],
    before_replace: Callable[[], None],
    fsync: Callable[[int], None] = os.fsync,
    replace: Callable[[Path, Path], None] = os.replace,
    commit: WriteCommit = "replace",
    directory: DirectoryHandle | None = None,
    renamer: NoReplaceRenamer | None = None,
) -> os.stat_result | None:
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
        commit: Replace as before, or create exclusively in the bound parent.
        directory: Held target parent, required for create-only commits.
        renamer: Exclusive renamer for create-only commits; defaults to the native implementation.

    Returns:
        The committed temp file's stat result for create-only, otherwise None.

    Raises:
        DesktopRequestError: Whatever ``before_replace`` raises.
        OSError: A failed write, flush or rename.
    """
    if commit == "create_only":
        if directory is None:
            raise ValueError("A create-only commit needs a bound parent directory.")
        return _create_only(
            name=target.name,
            data=data,
            mode=mode,
            before_replace=before_replace,
            directory=directory,
            renamer=renamer if renamer is not None else NoReplaceRenamer(),
            fsync=fsync,
        )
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
    return None


def _create_only(
    *,
    name: str,
    data: bytes,
    mode: int | None,
    before_replace: Callable[[], None],
    directory: DirectoryHandle,
    renamer: NoReplaceRenamer,
    fsync: Callable[[int], None],
) -> os.stat_result:
    """Commit a new file through its held parent and return the temp inode's version stamp."""
    if directory.entry_status(name=name) is not None:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST))
    temp_name: str = f"{_TEMP_PREFIX}{uuid4().hex}"
    descriptor: int = directory.create_exclusive_file(name=temp_name, mode=0o600)
    try:
        with os.fdopen(descriptor, "wb") as temp_file:
            temp_file.write(data)
            temp_file.flush()
            os.fchmod(temp_file.fileno(), NEW_FILE_MODE if mode is None else mode)
            fsync(temp_file.fileno())
            status: os.stat_result = os.fstat(temp_file.fileno())
        before_replace()
        if directory.entry_status(name=name) is not None:
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST))
        _commit_new_entry(directory=directory, temp_name=temp_name, name=name, renamer=renamer)
    except BaseException:
        _remove_save_temp(directory=directory, name=temp_name)
        raise
    _remove_save_temp(directory=directory, name=temp_name)
    try:
        os.fsync(directory.fileno())
    except OSError:
        pass  # A filesystem may refuse directory sync; the entry is already committed.
    return status


def _commit_new_entry(
    *, directory: DirectoryHandle, temp_name: str, name: str, renamer: NoReplaceRenamer
) -> None:
    """Use kernel exclusion, falling back only to an equally exclusive hard link."""
    try:
        renamer.rename(
            source_directory=directory, source_name=temp_name, target_directory=directory, target_name=name
        )
    except NoReplaceRenameUnsupportedError:
        try:
            os.link(
                temp_name,
                name,
                src_dir_fd=directory.fileno(),
                dst_dir_fd=directory.fileno(),
                follow_symlinks=False,
            )
        except OSError as failure:
            if failure.errno in _LINK_UNSUPPORTED:
                raise NoReplaceRenameUnsupportedError(
                    failure.errno, "Exclusive creation is unavailable."
                ) from failure
            raise


def _remove_save_temp(*, directory: DirectoryHandle, name: str) -> None:
    """Clean up without masking the preceding failure or a committed success."""
    try:
        directory.remove_file(name=name)
    except FileNotFoundError:
        pass
    except OSError as failure:
        log_warning(msg="desktop_workspace_save_temp_left", errno=failure.errno)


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
