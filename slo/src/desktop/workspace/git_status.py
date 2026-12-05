"""The working-tree status of one session's worktree: its branch and the files that differ from HEAD (114.b.E).

The desktop editor draws it as the header's branch, the explorer's ``M``/``A``/``U`` markers and the Changes list.
Two git commands run with ``cwd`` set to the workdir: ``git rev-parse --show-prefix`` (where the workdir sits in its
repository) and ``git status --porcelain=v1 -z -- .`` (the changes under the workdir). Porcelain paths are relative to
the repository root, so the prefix is cut off; a path outside the prefix or inside ``.git`` is dropped, so the
answer never names a file outside the worktree. Both commands are argv lists with stdin closed, and their timeouts add
up to the 3 s operation budget (D14), so a slow repository cannot hold the serial helper.
"""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath
from typing import Optional

from src.desktop.protocol import DesktopRequestError
from src.desktop.workspace.dao import WorkingTreeChange, WorkspaceChangedFileDAO, WorkspaceGitStatusResultDAO
from src.desktop.workspace.head_text import NOT_A_REPOSITORY_MARKER, GitCommandOutput, GitRunner
from src.desktop.workspace.limits import (
    GIT_PREFIX_TIMEOUT_SECONDS,
    GIT_STATUS_MAX_CHANGES,
    GIT_STATUS_MAX_PATH_BYTES,
    GIT_STATUS_TIMEOUT_SECONDS,
)

__all__ = ["read_git_status"]

_PREFIX_ARGV: list[str] = ["git", "rev-parse", "--show-prefix"]
_STATUS_ARGV: list[str] = [
    "git",
    "status",
    "--porcelain=v1",
    "-z",
    "--branch",
    "--untracked-files=all",
    "--no-renames",
    "--",
    ".",
]
_BRANCH_HEADER: str = "## "
_UNBORN_BRANCH_MARKERS: tuple[str, ...] = ("No commits yet on ", "Initial commit on ")
"""Headers of a repository without a commit (``Initial commit`` is git before 2.17)."""
_DETACHED_HEADER: str = "HEAD (no branch)"
_UPSTREAM_SEPARATOR: str = "..."
_GIT_FOLDER_NAME: str = ".git"
_TIMEOUT_MESSAGE: str = "Git did not answer in time."
_FAILURE_MESSAGE: str = "Git could not read the working-tree status."


def read_git_status(*, root: Path, runner: GitRunner) -> WorkspaceGitStatusResultDAO:
    """Return the branch and the changed files of a workdir.

    Blocking: the service runs it in a worker thread.

    Args:
        root (Path): The workdir (already resolved by the confinement); git runs here.
        runner (GitRunner): Runs the two git commands.

    Returns:
        WorkspaceGitStatusResultDAO: The branch (None when detached) and the changes, in git's order, with paths
            relative to ``root``; at most GIT_STATUS_MAX_CHANGES of them (``truncated`` when cut). ``is_repository``
            is false, with nothing else, when git is missing or ``root`` is in no repository.

    Raises:
        DesktopRequestError: ``internal_error`` when a command timed out or failed for another reason (the message
            never carries git's text, which can name paths).
    """
    prefix_output: Optional[GitCommandOutput] = _run_git(
        runner=runner, argv=_PREFIX_ARGV, root=root, timeout_seconds=GIT_PREFIX_TIMEOUT_SECONDS
    )
    if prefix_output is None or _is_outside_repository(output=prefix_output):
        return WorkspaceGitStatusResultDAO(is_repository=False)
    _ensure_git_succeeded(output=prefix_output)
    status_output: Optional[GitCommandOutput] = _run_git(
        runner=runner, argv=_STATUS_ARGV, root=root, timeout_seconds=GIT_STATUS_TIMEOUT_SECONDS
    )
    if status_output is None:
        return WorkspaceGitStatusResultDAO(is_repository=False)
    _ensure_git_succeeded(output=status_output)
    return _status_from_porcelain(
        porcelain=status_output.stdout.decode("utf-8", errors="replace"),
        prefix=prefix_output.stdout.decode("utf-8", errors="replace").strip(),
    )


def _run_git(
    *, runner: GitRunner, argv: list[str], root: Path, timeout_seconds: float
) -> Optional[GitCommandOutput]:
    """Run one git command.

    Args:
        runner (GitRunner): Runs it.
        argv (list[str]): The command.
        root (Path): The workdir.
        timeout_seconds (float): Longest wait.

    Returns:
        Optional[GitCommandOutput]: The output, or None when git could not be started (missing from PATH).

    Raises:
        DesktopRequestError: ``internal_error`` when the command outlived its timeout.
    """
    try:
        return runner.run(argv=argv, cwd=root, timeout_seconds=timeout_seconds)
    except subprocess.TimeoutExpired as timeout:
        raise DesktopRequestError(code="internal_error", message=_TIMEOUT_MESSAGE) from timeout
    except OSError:
        return None


def _is_outside_repository(*, output: GitCommandOutput) -> bool:
    """Whether a failed command says the workdir is in no repository.

    Args:
        output (GitCommandOutput): A finished command.

    Returns:
        bool: True for git's "not a git repository" failure.
    """
    return output.returncode != 0 and NOT_A_REPOSITORY_MARKER in output.stderr.decode(
        "utf-8", errors="replace"
    )


def _ensure_git_succeeded(*, output: GitCommandOutput) -> None:
    """Refuse a command that failed for a reason other than "no repository".

    Args:
        output (GitCommandOutput): A finished command.

    Raises:
        DesktopRequestError: ``internal_error`` with a fixed message when it exited non-zero.
    """
    if output.returncode != 0:
        raise DesktopRequestError(code="internal_error", message=_FAILURE_MESSAGE)


def _status_from_porcelain(*, porcelain: str, prefix: str) -> WorkspaceGitStatusResultDAO:
    """Build the status from ``git status --porcelain=v1 -z --branch`` output.

    Args:
        porcelain (str): The NUL-separated output: the ``## `` branch header, then one ``XY path`` per file.
        prefix (str): The workdir's path inside its repository, ending in ``/`` (``''`` at the repository root).

    Returns:
        WorkspaceGitStatusResultDAO: The branch and the changes under the workdir, cut at the limits.
    """
    branch: Optional[str] = None
    changes: list[WorkspaceChangedFileDAO] = []
    path_bytes: int = 0
    for record in filter(None, porcelain.split("\x00")):
        if record.startswith(_BRANCH_HEADER):
            branch = _branch_of(header=record[len(_BRANCH_HEADER) :])
            continue
        changed_file: Optional[WorkspaceChangedFileDAO] = _changed_file_of(record=record, prefix=prefix)
        if changed_file is None:
            continue
        path_bytes += len(changed_file.path.encode("utf-8"))
        if len(changes) == GIT_STATUS_MAX_CHANGES or path_bytes > GIT_STATUS_MAX_PATH_BYTES:
            return WorkspaceGitStatusResultDAO(
                is_repository=True, branch=branch, changes=changes, truncated=True
            )
        changes.append(changed_file)
    return WorkspaceGitStatusResultDAO(is_repository=True, branch=branch, changes=changes)


def _branch_of(*, header: str) -> Optional[str]:
    """Read the checked-out branch from the status header.

    Args:
        header (str): The header after ``## ``: ``main...origin/main [ahead 1]``, ``No commits yet on main`` or
            ``HEAD (no branch)``.

    Returns:
        Optional[str]: The branch name, or None for a detached HEAD.
    """
    if header.startswith(_DETACHED_HEADER):
        return None
    for marker in _UNBORN_BRANCH_MARKERS:
        if header.startswith(marker):
            return header[len(marker) :]
    return header.split(_UPSTREAM_SEPARATOR, 1)[0].split(" ", 1)[0]


def _changed_file_of(*, record: str, prefix: str) -> Optional[WorkspaceChangedFileDAO]:
    """Read one ``XY path`` record as a changed file of the workdir.

    Args:
        record (str): Two status letters, a space, and the path relative to the repository root.
        prefix (str): The workdir's path inside its repository.

    Returns:
        Optional[WorkspaceChangedFileDAO]: The file with its path relative to the workdir, or None for a path
            outside the workdir, inside ``.git``, or a folder (a nested repository git does not look into).
    """
    repository_path: str = record[3:]
    if not repository_path.startswith(prefix) or repository_path.endswith("/"):
        return None
    relative_path: str = repository_path[len(prefix) :]
    if relative_path == "" or _GIT_FOLDER_NAME in PurePosixPath(relative_path).parts:
        return None
    return WorkspaceChangedFileDAO(path=relative_path, change=_change_of(status_letters=record[:2]))


def _change_of(*, status_letters: str) -> WorkingTreeChange:
    """Name the change of one porcelain ``XY`` pair (X: index, Y: working tree).

    Args:
        status_letters (str): The two status letters.

    Returns:
        WorkingTreeChange: ``untracked`` for ``??``; ``deleted`` when either side deleted it; ``added`` when the
            index added it; ``modified`` for everything else (edits, type changes, merge conflicts).
    """
    if status_letters == "??":
        return "untracked"
    if "D" in status_letters:
        return "deleted"
    if status_letters[0] == "A":
        return "added"
    return "modified"
