"""The working-tree status of a session's worktree, for the editor's Changes list and markers (114.b.E).

Every case runs the real ``git`` in a real repository under ``tmp_path``. The only doubles are runners that record
the commands or answer like a ``git`` that outlived its timeout; the subprocess adapter is proven in
``test_head_text.py``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import DesktopRequestError, WorkspaceGitStatusPayloadDAO
from src.desktop.workspace.dao import WorkspaceChangedFileDAO, WorkspaceGitStatusResultDAO
from src.desktop.workspace.git_status import read_git_status
from src.desktop.workspace.head_text import GitCommandOutput, SubprocessGitRunner
from src.desktop.workspace.limits import (
    GIT_PREFIX_TIMEOUT_SECONDS,
    GIT_STATUS_MAX_CHANGES,
    GIT_STATUS_TIMEOUT_SECONDS,
    WORKSPACE_OPERATION_BUDGET_SECONDS,
)
from tests.desktop.workspace.test_head_text import committed_repository, git
from tests.desktop.workspace.test_workspace_file_service import WorkspaceUnderTest, build_workspace


def status_of(*, root: Path) -> WorkspaceGitStatusResultDAO:
    """Read a workdir's status with the real git.

    Args:
        root (Path): The workdir.

    Returns:
        WorkspaceGitStatusResultDAO: The status.
    """
    return read_git_status(root=root, runner=SubprocessGitRunner())


def changes_of(*, result: WorkspaceGitStatusResultDAO) -> dict[str, str]:
    """Map each changed path to its change kind.

    Args:
        result (WorkspaceGitStatusResultDAO): A status.

    Returns:
        dict[str, str]: Change kind by path.
    """
    return {changed_file.path: changed_file.change for changed_file in result.changes}


class RecordingGitRunner:
    """Records each command and answers like git in a clean repository on ``main``."""

    def __init__(self) -> None:
        """Start with no recorded command."""
        self.calls: list[tuple[list[str], Path, float]] = []

    def run(self, *, argv: list[str], cwd: Path, timeout_seconds: float) -> GitCommandOutput:
        """Record the command and answer with an empty prefix or a clean status.

        Args:
            argv (list[str]): The command.
            cwd (Path): Its folder.
            timeout_seconds (float): Its timeout.

        Returns:
            GitCommandOutput: A success.
        """
        self.calls.append((argv, cwd, timeout_seconds))
        stdout: bytes = b"\n" if "rev-parse" in argv else b"## main\x00"
        return GitCommandOutput(returncode=0, stdout=stdout, stderr=b"")


class TestReadGitStatus:
    """``read_git_status`` reports the branch and every changed file under the workdir."""

    def test_reports_modified_added_deleted_and_untracked_files_on_the_branch(self, tmp_path: Path) -> None:
        """Each kind of change is named once, by its path relative to the workdir; clean and ignored files are not."""
        root: Path = committed_repository(
            root=tmp_path / "repo",
            files={"src/a.ts": b"a\n", "src/gone.ts": b"g\n", "clean.ts": b"c\n", ".gitignore": b"dist/\n"},
        )
        (root / "src/a.ts").write_bytes(b"edited\n")
        (root / "src/gone.ts").unlink()
        (root / "src/staged.ts").write_bytes(b"s\n")
        git(cwd=root, args=["add", "src/staged.ts"])
        (root / "notes/todo.md").parent.mkdir()
        (root / "notes/todo.md").write_bytes(b"t\n")
        (root / "dist").mkdir()
        (root / "dist/bundle.js").write_bytes(b"x")
        git(cwd=root, args=["checkout", "-q", "-b", "feat/grace-window"])

        result: WorkspaceGitStatusResultDAO = status_of(root=root)

        assert result.is_repository is True
        assert result.branch == "feat/grace-window"
        assert changes_of(result=result) == {
            "src/a.ts": "modified",
            "src/gone.ts": "deleted",
            "src/staged.ts": "added",
            "notes/todo.md": "untracked",
        }
        assert result.truncated is False

    @pytest.mark.ci_excluded(reason="flaky")
    def test_clean_repository_has_no_changes(self, tmp_path: Path) -> None:
        """A worktree equal to HEAD lists nothing."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"a.ts": b"a\n"})

        result: WorkspaceGitStatusResultDAO = status_of(root=root)

        assert result.is_repository is True
        assert result.changes == []

    def test_unborn_head_names_its_branch_and_lists_files_as_untracked(self, tmp_path: Path) -> None:
        """A repository without a commit still has a branch; every file is new."""
        root: Path = tmp_path / "repo"
        root.mkdir()
        git(cwd=root, args=["init", "-q", "-b", "trunk"])
        (root / "a.ts").write_bytes(b"a\n")

        result: WorkspaceGitStatusResultDAO = status_of(root=root)

        assert result.branch == "trunk"
        assert changes_of(result=result) == {"a.ts": "untracked"}

    def test_detached_head_has_no_branch(self, tmp_path: Path) -> None:
        """A checkout of a commit reports no branch."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"a.ts": b"a\n"})
        git(cwd=root, args=["checkout", "-q", "--detach"])

        result: WorkspaceGitStatusResultDAO = status_of(root=root)

        assert result.is_repository is True
        assert result.branch is None

    def test_workdir_below_the_repository_root_sees_only_its_own_files(self, tmp_path: Path) -> None:
        """Paths are relative to the workdir, and a change outside it is not reported."""
        repository: Path = committed_repository(
            root=tmp_path / "repo", files={"root.ts": b"r\n", "packages/app/a.ts": b"a\n"}
        )
        (repository / "root.ts").write_bytes(b"edited\n")
        (repository / "packages/app/a.ts").write_bytes(b"edited\n")

        result: WorkspaceGitStatusResultDAO = status_of(root=repository / "packages/app")

        assert changes_of(result=result) == {"a.ts": "modified"}

    def test_path_with_spaces_and_non_ascii_letters_is_reported_as_written(self, tmp_path: Path) -> None:
        """``-z`` output is not quoted, so unusual names arrive unchanged."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"a.ts": b"a\n"})
        (root / "my naïve file.ts").write_bytes(b"x\n")

        assert changes_of(result=status_of(root=root)) == {"my naïve file.ts": "untracked"}

    def test_folder_outside_any_repository_is_not_a_repository(self, tmp_path: Path) -> None:
        """A workdir git does not know reports no repository and no changes."""
        root: Path = tmp_path / "plain"
        root.mkdir()
        (root / "a.ts").write_bytes(b"a\n")

        result: WorkspaceGitStatusResultDAO = status_of(root=root)

        assert result == WorkspaceGitStatusResultDAO(is_repository=False)

    def test_missing_git_is_not_a_repository(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without ``git`` on PATH the worktree is treated as having no repository."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"a.ts": b"a\n"})
        monkeypatch.setenv("PATH", "")

        assert status_of(root=root).is_repository is False

    def test_more_changes_than_the_limit_are_cut_and_marked_truncated(self, tmp_path: Path) -> None:
        """One answer carries at most GIT_STATUS_MAX_CHANGES files, so it always fits one frame."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"a.ts": b"a\n"})
        (root / "many").mkdir()
        for index in range(GIT_STATUS_MAX_CHANGES + 5):
            (root / "many" / f"f{index}.txt").write_bytes(b"")

        result: WorkspaceGitStatusResultDAO = status_of(root=root)

        assert len(result.changes) == GIT_STATUS_MAX_CHANGES
        assert result.truncated is True

    def test_runs_both_commands_from_the_workdir_inside_the_three_second_budget(self, tmp_path: Path) -> None:
        """Argv lists in the workdir; the two timeouts add up to the operation budget (D14)."""
        runner: RecordingGitRunner = RecordingGitRunner()

        read_git_status(root=tmp_path, runner=runner)

        assert runner.calls == [
            (["git", "rev-parse", "--show-prefix"], tmp_path, GIT_PREFIX_TIMEOUT_SECONDS),
            (
                [
                    "git",
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--branch",
                    "--untracked-files=all",
                    "--no-renames",
                    "--",
                    ".",
                ],
                tmp_path,
                GIT_STATUS_TIMEOUT_SECONDS,
            ),
        ]
        assert GIT_PREFIX_TIMEOUT_SECONDS + GIT_STATUS_TIMEOUT_SECONDS <= WORKSPACE_OPERATION_BUDGET_SECONDS

    def test_a_git_that_does_not_answer_in_time_is_refused(self, tmp_path: Path) -> None:
        """A timed-out command becomes a refusal with a fixed message, so the request still answers."""

        class SlowGitRunner:
            """Answers like a ``git`` that outlived its timeout."""

            def run(self, *, argv: list[str], cwd: Path, timeout_seconds: float) -> GitCommandOutput:
                """Raise the subprocess timeout.

                Args:
                    argv (list[str]): The command.
                    cwd (Path): Its folder.
                    timeout_seconds (float): Its timeout.

                Raises:
                    subprocess.TimeoutExpired: Always.
                """
                raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout_seconds)

        with pytest.raises(DesktopRequestError) as refusal:
            read_git_status(root=tmp_path, runner=SlowGitRunner())

        assert refusal.value.error.code == "internal_error"
        assert refusal.value.error.message == "Git did not answer in time."


class TestWorkspaceGitStatusService:
    """``WorkspaceFileService.git_status`` reads the status of the session's own worktree."""

    async def test_reports_the_session_worktree_changes(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """The session's workdir is the folder git runs in."""
        committed_repository(root=tmp_path / "w", files={"src/a.ts": b"a\n"})
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        workspace.write(relative="src/a.ts", content=b"edited\n")

        result: WorkspaceGitStatusResultDAO = await workspace.service.git_status(
            payload=WorkspaceGitStatusPayloadDAO(session_id=workspace.session_id)
        )

        assert result.changes == [WorkspaceChangedFileDAO(path="src/a.ts", change="modified")]

    async def test_unknown_session_is_refused(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A session the store does not know is ``session_not_found`` before git runs."""
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )

        with pytest.raises(DesktopRequestError) as refusal:
            await workspace.service.git_status(
                payload=WorkspaceGitStatusPayloadDAO(session_id="00000000-0000-4000-8000-000000000000")
            )

        assert refusal.value.error.code == "session_not_found"
