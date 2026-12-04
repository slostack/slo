"""The committed (HEAD) version of one worktree file, for the desktop diff editor (114.a.6 §6.3.4).

``git show HEAD:./<relative>`` runs with ``cwd`` set to the session's workdir. The ``./`` makes git read the path
relative to ``cwd``, so a workdir below the repository root (a package of a monorepo) reads its own file, not the
root's file of the same name. The command is an argv list (never a shell), with stdin closed and a 3 s timeout
(D14), so a slow repository cannot hold the serial helper.
"""

from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from src.desktop.protocol import DesktopRequestError
from src.desktop.workspace.dao import WorkspaceHeadTextResultDAO
from src.desktop.workspace.limits import BINARY_SNIFF_BYTES, GIT_SHOW_TIMEOUT_SECONDS, HEAD_TEXT_MAX_BYTES

__all__ = [
    "NOT_A_REPOSITORY_MARKER",
    "GitCommandOutput",
    "GitRunner",
    "SubprocessGitRunner",
    "read_head_text",
]

NOT_A_REPOSITORY_MARKER: str = "not a git repository"
"""Git's message for a folder outside every repository (read with ``LC_ALL=C``)."""
_ABSENT_FROM_HEAD_MARKERS: tuple[str, ...] = (
    "does not exist",
    "exists on disk, but not in",
    "invalid object name 'HEAD'",
)
"""Git's messages for a path missing from HEAD, or an unborn HEAD (as ``GitDiffContentService`` matches them)."""


class GitCommandOutput(BaseModel):
    """What one finished git command returned."""

    model_config = ConfigDict(frozen=True)

    returncode: int = Field(description="Exit status; 0 is success.")
    stdout: bytes = Field(description="Standard output, raw.")
    stderr: bytes = Field(description="Standard error, raw.")


class GitRunner(Protocol):
    """Runs one git command. The real adapter is ``SubprocessGitRunner``."""

    def run(self, *, argv: list[str], cwd: Path, timeout_seconds: float) -> GitCommandOutput:
        """Run ``argv`` in ``cwd`` and wait at most ``timeout_seconds``.

        Raises:
            subprocess.TimeoutExpired: The command outlived its timeout (it is killed).
            OSError: The program could not be started (``git`` missing).
        """
        ...


class SubprocessGitRunner:
    """Runs git as a child process: argv list, no shell, stdin closed, C locale for stable messages."""

    def run(self, *, argv: list[str], cwd: Path, timeout_seconds: float) -> GitCommandOutput:
        """Run one command and capture its output.

        Args:
            argv (list[str]): The program and its arguments.
            cwd (Path): Folder the command runs in.
            timeout_seconds (float): Longest wait; the child is killed after it.

        Returns:
            GitCommandOutput: Exit status and both outputs.

        Raises:
            subprocess.TimeoutExpired: The command outlived its timeout.
            OSError: The program could not be started.
        """
        completed: subprocess.CompletedProcess[bytes] = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout_seconds,
            env={**os.environ, "LC_ALL": "C"},
            check=False,
        )
        return GitCommandOutput(returncode=completed.returncode, stdout=completed.stdout, stderr=completed.stderr)


def read_head_text(*, root: Path, relative_path: str, runner: GitRunner) -> WorkspaceHeadTextResultDAO:
    """Return the HEAD version of one file of a workdir, or why there is none.

    Blocking: the service runs it in a worker thread.

    Args:
        root (Path): The workdir (already resolved by the confinement); git runs here.
        relative_path (str): Confined posix path relative to ``root``.
        runner (GitRunner): Runs the ``git show`` command.

    Returns:
        WorkspaceHeadTextResultDAO: The text (base64), or ``exists_in_head = false`` for an untracked file or an
            unborn HEAD; ``reason = not_a_repository`` when git is missing or the workdir is in no repository;
            ``reason = over_limit`` above HEAD_TEXT_MAX_BYTES; ``is_binary`` for a NUL in the first 8 KiB.

    Raises:
        DesktopRequestError: ``internal_error`` when git timed out or failed for another reason.
    """
    try:
        output: GitCommandOutput = runner.run(
            argv=["git", "show", "--no-ext-diff", "--no-textconv", f"HEAD:./{relative_path}"],
            cwd=root,
            timeout_seconds=GIT_SHOW_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as timeout:
        raise DesktopRequestError(code="internal_error", message="Git did not answer in time.") from timeout
    except OSError:
        return WorkspaceHeadTextResultDAO(path=relative_path, exists_in_head=False, reason="not_a_repository")
    if output.returncode != 0:
        return _absent_result(relative_path=relative_path, stderr=output.stderr)
    if len(output.stdout) > HEAD_TEXT_MAX_BYTES:
        return WorkspaceHeadTextResultDAO(path=relative_path, exists_in_head=True, reason="over_limit")
    if b"\x00" in output.stdout[:BINARY_SNIFF_BYTES]:
        return WorkspaceHeadTextResultDAO(path=relative_path, exists_in_head=True, is_binary=True)
    return WorkspaceHeadTextResultDAO(
        path=relative_path,
        exists_in_head=True,
        content_base64=base64.b64encode(output.stdout).decode("ascii"),
    )


def _absent_result(*, relative_path: str, stderr: bytes) -> WorkspaceHeadTextResultDAO:
    """Interpret a failed ``git show``.

    Args:
        relative_path (str): The path asked for.
        stderr (bytes): Git's error output.

    Returns:
        WorkspaceHeadTextResultDAO: Not in HEAD, or not a repository.

    Raises:
        DesktopRequestError: ``internal_error`` for any other git failure (the message never carries git's text,
            which can name paths).
    """
    message: str = stderr.decode("utf-8", errors="replace")
    if NOT_A_REPOSITORY_MARKER in message:
        return WorkspaceHeadTextResultDAO(path=relative_path, exists_in_head=False, reason="not_a_repository")
    if any(marker in message for marker in _ABSENT_FROM_HEAD_MARKERS):
        return WorkspaceHeadTextResultDAO(path=relative_path, exists_in_head=False)
    raise DesktopRequestError(code="internal_error", message="Git could not read the HEAD version.")
