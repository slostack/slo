"""Worktree confinement: the one owner of "may this path be touched?" (114.a.4 §6.3.2).

A user or an agent names a path; the desktop helper may read it only when it lies inside the session's
worktree after every symlink is followed, and never inside ``.git``. The rules run in a fixed order so
each refusal has one stable code.

Residual risk, accepted (114 §7.1): a symlink swapped between this check and the open. The threat is
a local agent in the same worktree, not an adversary racing the helper.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

from src.desktop.protocol import DesktopRequestError
from src.desktop.workspace.limits import PATH_MAX_CHARS

__all__ = ["ConfinedPathDAO", "WorktreeConfinement"]

_GIT_FOLDER_NAME: str = ".git"
_FIRST_PRINTABLE_CODE_POINT: int = 0x20
_PATH_INVALID_MESSAGE: str = "That path is not available."
_PATH_OUTSIDE_MESSAGE: str = "This path is outside the session's worktree."


class ConfinedPathDAO(BaseModel):
    """A path proven to lie inside a worktree."""

    model_config = ConfigDict(frozen=True)

    relative: str = Field(description="Posix path relative to the root; '' for the root itself.")
    absolute: Path = Field(description="Resolved absolute path (symlinks followed).")
    is_symlink: bool = Field(default=False, description="Whether the path as written names a symlink.")


class WorktreeConfinement:
    """Decides whether a user-supplied path may be touched, and resolves it.

    WHAT: Resolves a raw path against one worktree root and refuses every spelling that leaves the
        root, names ``.git``, or is malformed.
    WHO: Built per request by ``WorkspaceFileService`` from the session's own workdir.
    WHEN: Before any file of the worktree is opened, listed or stat'ed.
    """

    def __init__(self, *, root: Path) -> None:
        """Resolve the root once, following symlinks.

        Args:
            root (Path): The session's workdir.

        Raises:
            DesktopRequestError: ``workspace_unavailable`` when the root is missing or not a folder.
        """
        try:
            resolved_root: Path = root.resolve(strict=True)
        except OSError as error:
            raise _workspace_unavailable() from error
        if not resolved_root.is_dir():
            raise _workspace_unavailable()
        self._root: Path = resolved_root

    def root_entry(self) -> ConfinedPathDAO:
        """Return the worktree root itself as a confined path.

        Returns:
            ConfinedPathDAO: ``relative`` is '' and ``absolute`` is the resolved root.
        """
        return ConfinedPathDAO(relative="", absolute=self._root)

    def resolve_inside(self, *, raw_path: str, must_exist: bool) -> ConfinedPathDAO:
        """Return the confined path, or refuse it.

        Rules, in order: shape (non-empty, at most 4,096 characters, no control character); no ``~``
        expansion; no ``..`` in a relative path; the resolved path (symlinks followed) is the root or
        under it; no ``.git`` component; existence.

        Args:
            raw_path (str): Path as the user or the agent wrote it, relative or absolute.
            must_exist (bool): True for reads; False for a new file, whose parent folder must exist.

        Returns:
            ConfinedPathDAO: The path relative to the root and its resolved absolute form.

        Raises:
            DesktopRequestError: ``path_invalid`` for a malformed path or a ``.git`` component;
                ``path_outside_worktree`` for ``..`` or a path that resolves outside the root;
                ``file_not_found`` when it (or, for a new file, its folder) does not exist.
        """
        _ensure_path_shape(raw_path=raw_path)
        written: Path = self._written_path(raw_path=raw_path)
        resolved: Path = written.resolve(strict=False)
        if resolved != self._root and self._root not in resolved.parents:
            raise DesktopRequestError(code="path_outside_worktree", message=_PATH_OUTSIDE_MESSAGE)
        relative: PurePosixPath = PurePosixPath(resolved.relative_to(self._root).as_posix())
        if _GIT_FOLDER_NAME in relative.parts:
            raise DesktopRequestError(code="path_invalid", message=_PATH_INVALID_MESSAGE)
        _ensure_present(resolved=resolved, must_exist=must_exist)
        return ConfinedPathDAO(
            relative="" if relative == PurePosixPath(".") else str(relative),
            absolute=resolved,
            is_symlink=written.is_symlink(),
        )

    def _written_path(self, *, raw_path: str) -> Path:
        """Return the path as written, joined to the root when relative, before any symlink is followed.

        No ``~`` expansion happens: ``~/x`` is a relative name.

        Args:
            raw_path (str): A path that passed the shape check.

        Returns:
            Path: An absolute, unresolved path.

        Raises:
            DesktopRequestError: ``path_outside_worktree`` for a relative path with a ``..`` component,
                even one that would stay inside (parity with the TUI's diff service).
        """
        candidate: Path = Path(raw_path)
        if candidate.is_absolute():
            return candidate
        if ".." in PurePosixPath(raw_path).parts:
            raise DesktopRequestError(code="path_outside_worktree", message=_PATH_OUTSIDE_MESSAGE)
        return self._root / candidate


def _ensure_path_shape(*, raw_path: str) -> None:
    """Refuse an empty, over-long or control-character path before touching the disk.

    Args:
        raw_path (str): Path as received.

    Raises:
        DesktopRequestError: ``path_invalid``.
    """
    is_malformed: bool = (
        raw_path == ""
        or len(raw_path) > PATH_MAX_CHARS
        or any(ord(character) < _FIRST_PRINTABLE_CODE_POINT for character in raw_path)
    )
    if is_malformed:
        raise DesktopRequestError(code="path_invalid", message=_PATH_INVALID_MESSAGE)


def _ensure_present(*, resolved: Path, must_exist: bool) -> None:
    """Refuse a missing path, or a new file whose folder is missing.

    Args:
        resolved (Path): Resolved path inside the root.
        must_exist (bool): Whether the path itself must exist.

    Raises:
        DesktopRequestError: ``file_not_found``.
    """
    is_missing: bool = not resolved.exists() if must_exist else not resolved.parent.is_dir()
    if is_missing:
        raise DesktopRequestError(code="file_not_found", message="File not found.")


def _workspace_unavailable() -> DesktopRequestError:
    """Build the error for a worktree that cannot be used.

    Returns:
        DesktopRequestError: ``workspace_unavailable``.
    """
    return DesktopRequestError(
        code="workspace_unavailable", message="This session's folder is not available."
    )
