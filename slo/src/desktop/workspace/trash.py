"""Move an entry to the node's same-device Trash without replacing another entry."""

from __future__ import annotations

import errno
import os
import stat
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_from_bytes
from uuid import uuid4

from config.logger import log_warning
from src.desktop.workspace.no_replace_rename import NoReplaceRenamer, NoReplaceRenameUnsupportedError
from src.utils.directory_handle import DirectoryChangedError, DirectoryHandle, ensure_component

_PERMISSION = "This node does not let Slo use the Trash."
_CHANGED = "The Trash folder changed; nothing changed."
_OTHER_DEVICE = "This entry is on a filesystem without a Trash."
_NAME_TAKEN = "The Trash already holds entries with this name."
_UNSUPPORTED = "This node's filesystem cannot move to the Trash safely."
_MOVE_FAILED = "The entry could not be moved to the Trash; nothing changed."


class TrashUnavailableError(Exception):
    """A move to Trash was refused; the source was not deleted."""

    def __init__(self, *, reason: str) -> None:
        """Carry a path-free reason suitable for the permanent delete prompt.

        Args:
            reason (str): Fixed, path-free text shown to the operator.
        """
        super().__init__(reason)
        self.reason: str = reason


class NodeTrash:
    """Own the platform Trash layout, metadata and no-replace move."""

    def __init__(self, *, renamer: NoReplaceRenamer | None = None, home: Path | None = None) -> None:
        """Use the node's home and native renamer unless a test supplies them.

        Args:
            renamer (NoReplaceRenamer | None): No-replace rename primitive; the native one when None.
            home (Path | None): Home folder holding the Trash; ``Path.home()`` when None.
        """
        self._renamer: NoReplaceRenamer = renamer if renamer is not None else NoReplaceRenamer()
        self._home: Path | None = home

    def take(
        self, *, source: DirectoryHandle, name: str, status: os.stat_result, original_path: Path
    ) -> None:
        """Move a non-link to Trash, or refuse with the original entry intact.

        The caller retains the source handle. Linux metadata is exclusive and
        written before the move; failing attempts remove only their own file.

        Args:
            source (DirectoryHandle): Held folder that contains the entry.
            name (str): Single-component name of the entry.
            status (os.stat_result): The entry's own no-follow status.
            original_path (Path): Resolved path recorded in Linux ``.trashinfo`` metadata.

        Raises:
            ValueError: The name is not a single component.
            TrashUnavailableError: The entry is a link, there is no usable Trash, the Trash is on
                another device, or the move was refused; the original entry is untouched.
        """
        ensure_component(name=name)
        if stat.S_ISLNK(status.st_mode):
            raise TrashUnavailableError(
                reason="A link cannot be moved to the Trash. Delete the link permanently instead."
            )
        try:
            with ExitStack() as handles:
                files, info = self._open_trash(handles=handles)
                if status.st_dev != files.status().st_dev:
                    raise TrashUnavailableError(reason=_OTHER_DEVICE)
                self._move_with_collision_retry(
                    source=source, name=name, files=files, info=info, original_path=original_path
                )
        except OSError as failure:
            raise TrashUnavailableError(reason=_trash_reason(failure=failure)) from failure

    def _open_trash(self, *, handles: ExitStack) -> tuple[DirectoryHandle, DirectoryHandle | None]:
        """Open the Trash layout with search permission and register every handle."""
        home: Path = self._home if self._home is not None else Path.home()
        linux: bool = sys.platform.startswith("linux")
        if linux:
            data_home = os.environ.get("XDG_DATA_HOME")
            root = (Path(data_home) if data_home else home / ".local/share") / "Trash"
        elif sys.platform == "darwin":
            root = home / ".Trash"
        else:
            raise TrashUnavailableError(reason="This node has no Trash.")
        try:
            root.lstat()
        except FileNotFoundError as failure:
            raise TrashUnavailableError(reason="This node has no Trash folder.") from failure
        # Resolve ancestors (e.g. /var on macOS), but do not redirect a replaced Trash root or child.
        try:
            resolved_root: Path = root.parent.resolve(strict=True) / root.name
        except RuntimeError:  # Python 3.11 reports a symlink loop so; callers handle OSError
            raise OSError(errno.ELOOP, "symlink loop") from None
        folder: DirectoryHandle = DirectoryHandle.open_walked(path=resolved_root, access="search")
        handles.callback(_close_trash_handle, directory=folder)
        if not linux:
            return folder, None
        files: DirectoryHandle = _open_linux_folder(parent=folder, name="files", handles=handles)
        info: DirectoryHandle = _open_linux_folder(parent=folder, name="info", handles=handles)
        return files, info

    def _move_with_collision_retry(
        self,
        *,
        source: DirectoryHandle,
        name: str,
        files: DirectoryHandle,
        info: DirectoryHandle | None,
        original_path: Path,
    ) -> None:
        """Try the original name and one discretely suffixed name, without replacing either."""
        try:
            self._move(
                source=source,
                name=name,
                files=files,
                target_name=name,
                info=info,
                original_path=original_path,
            )
        except FileExistsError:
            path = Path(name)
            self._move(
                source=source,
                name=name,
                files=files,
                target_name=f"{path.stem} {uuid4().hex[:8]}{path.suffix}",
                info=info,
                original_path=original_path,
            )

    def _move(
        self,
        *,
        source: DirectoryHandle,
        name: str,
        files: DirectoryHandle,
        target_name: str,
        info: DirectoryHandle | None,
        original_path: Path,
    ) -> None:
        """Commit one Trash attempt; never clean up pre-existing metadata."""
        info_name: str = f"{target_name}.trashinfo"
        if info is not None:
            _create_trashinfo(directory=info, name=info_name, original_path=original_path)
        try:
            self._renamer.rename(
                source_directory=source, source_name=name, target_directory=files, target_name=target_name
            )
        except BaseException:
            if info is not None:
                _remove_trashinfo(directory=info, name=info_name)
            raise


def _open_linux_folder(*, parent: DirectoryHandle, name: str, handles: ExitStack) -> DirectoryHandle:
    """Create an absent Trash subdirectory and open it without following links."""
    if parent.entry_status(name=name) is None:
        try:
            parent.make_directory(name=name, mode=0o700)
        except FileExistsError:
            pass  # Another Trash user created it; the no-follow open still validates it.
    folder: DirectoryHandle = parent.open_directory(parts=(name,), access="search")
    handles.callback(_close_trash_handle, directory=folder)
    return folder


def _create_trashinfo(*, directory: DirectoryHandle, name: str, original_path: Path) -> None:
    """Write Linux Trash metadata; clean up a partial write without masking its error."""
    encoded_path: str = quote_from_bytes(os.fsencode(original_path))
    deleted_at: str = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    data: bytes = f"[Trash Info]\nPath={encoded_path}\nDeletionDate={deleted_at}\n".encode("ascii")
    fd: int = directory.create_exclusive_file(name=name, mode=0o600)
    try:
        with os.fdopen(fd, "wb") as metadata:
            metadata.write(data)
    except BaseException:
        _remove_trashinfo(directory=directory, name=name)
        raise


def _remove_trashinfo(*, directory: DirectoryHandle, name: str) -> None:
    """Best-effort cleanup of this attempt's metadata, never masking a refusal."""
    try:
        directory.remove_file(name=name)
    except FileNotFoundError:
        pass
    except OSError as failure:
        log_warning(msg="desktop_workspace_trashinfo_left", errno=failure.errno)


def _close_trash_handle(*, directory: DirectoryHandle) -> None:
    """Close a Trash handle without converting a committed move into a refusal."""
    try:
        directory.close()
    except OSError as failure:
        log_warning(msg="desktop_workspace_trash_close_failed", errno=failure.errno)


def _trash_reason(*, failure: OSError) -> str:
    """Translate a failed Trash operation into a stable, path-free reason."""
    if isinstance(failure, NoReplaceRenameUnsupportedError):
        return _UNSUPPORTED
    if isinstance(failure, DirectoryChangedError):
        return _CHANGED
    return {
        errno.EXDEV: _OTHER_DEVICE,
        errno.EPERM: _PERMISSION,
        errno.EACCES: _PERMISSION,
        errno.EEXIST: _NAME_TAKEN,
    }.get(failure.errno or 0, _MOVE_FAILED)
