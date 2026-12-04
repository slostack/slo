"""The HEAD version of a worktree file, for the desktop diff editor (114.a.6 §6.3.4).

Every case runs the real ``git`` in a real repository under ``tmp_path``. The only double is a recording runner that
checks the argument shape and the timeout; the subprocess adapter itself is proven with a real child process.
"""

from __future__ import annotations

import base64
import subprocess
import sys
from pathlib import Path

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import DesktopRequestError, WorkspaceHeadTextPayloadDAO
from src.desktop.workspace.dao import WorkspaceHeadTextResultDAO
from src.desktop.workspace.head_text import (
    GitCommandOutput,
    SubprocessGitRunner,
    read_head_text,
)
from src.desktop.workspace.limits import GIT_SHOW_TIMEOUT_SECONDS, HEAD_TEXT_MAX_BYTES
from tests.desktop.workspace.test_workspace_file_service import WorkspaceUnderTest, build_workspace


def git(*, cwd: Path, args: list[str]) -> None:
    """Run one git command for test setup, with a fixed identity.

    Args:
        cwd (Path): Folder to run in.
        args (list[str]): Arguments after ``git``.
    """
    subprocess.run(
        ["git", "-c", "user.email=slo@example.com", "-c", "user.name=Slo", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def committed_repository(*, root: Path, files: dict[str, bytes]) -> Path:
    """Create a repository whose HEAD holds ``files``.

    Args:
        root (Path): Repository folder; created here.
        files (dict[str, bytes]): Posix paths and their committed bytes.

    Returns:
        Path: The repository root.
    """
    root.mkdir(parents=True, exist_ok=True)
    git(cwd=root, args=["init", "-q"])
    for relative, content in files.items():
        path: Path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    git(cwd=root, args=["add", "-A"])
    git(cwd=root, args=["commit", "-qm", "initial"])
    return root


def head_of(*, root: Path, relative_path: str) -> WorkspaceHeadTextResultDAO:
    """Read one file's HEAD version with the real git.

    Args:
        root (Path): The workdir.
        relative_path (str): Posix path relative to the workdir.

    Returns:
        WorkspaceHeadTextResultDAO: The result.
    """
    return read_head_text(root=root, relative_path=relative_path, runner=SubprocessGitRunner())


def text_of(*, result: WorkspaceHeadTextResultDAO) -> str:
    """Decode the HEAD text a result carries.

    Args:
        result (WorkspaceHeadTextResultDAO): A result with content.

    Returns:
        str: The UTF-8 text.
    """
    assert result.content_base64 is not None
    return base64.b64decode(result.content_base64).decode("utf-8")


class RecordingGitRunner:
    """Records the one command it is asked to run and answers like a successful ``git show``."""

    def __init__(self) -> None:
        """Start with no recorded command."""
        self.calls: list[tuple[list[str], Path, float]] = []

    def run(self, *, argv: list[str], cwd: Path, timeout_seconds: float) -> GitCommandOutput:
        """Record the command.

        Args:
            argv (list[str]): The command.
            cwd (Path): Its folder.
            timeout_seconds (float): Its timeout.

        Returns:
            GitCommandOutput: A success with the text ``x``.
        """
        self.calls.append((argv, cwd, timeout_seconds))
        return GitCommandOutput(returncode=0, stdout=b"x\n", stderr=b"")


class TestReadHeadText:
    """``read_head_text`` returns what HEAD holds for one path, or why it holds nothing."""

    def test_tracked_file_returns_the_head_text_not_the_working_text(self, tmp_path: Path) -> None:
        """An edited tracked file answers with its committed text."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"src/a.ts": b"committed\n"})
        (root / "src/a.ts").write_bytes(b"edited\n")

        result: WorkspaceHeadTextResultDAO = head_of(root=root, relative_path="src/a.ts")

        assert result.exists_in_head is True
        assert text_of(result=result) == "committed\n"
        assert result.is_binary is False
        assert result.reason is None
        assert result.path == "src/a.ts"

    def test_untracked_file_is_not_in_head(self, tmp_path: Path) -> None:
        """A file added after the commit has no HEAD version."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"a.ts": b"a\n"})
        (root / "new.ts").write_bytes(b"new\n")

        result: WorkspaceHeadTextResultDAO = head_of(root=root, relative_path="new.ts")

        assert result.exists_in_head is False
        assert result.content_base64 is None
        assert result.reason is None

    def test_path_absent_from_disk_and_head_is_not_in_head(self, tmp_path: Path) -> None:
        """A path neither on disk nor in HEAD is simply absent."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"a.ts": b"a\n"})

        assert head_of(root=root, relative_path="missing.ts").exists_in_head is False

    def test_unborn_head_is_not_in_head(self, tmp_path: Path) -> None:
        """A repository without a commit has no HEAD version of anything."""
        root: Path = tmp_path / "repo"
        root.mkdir()
        git(cwd=root, args=["init", "-q"])
        (root / "a.ts").write_bytes(b"a\n")

        result: WorkspaceHeadTextResultDAO = head_of(root=root, relative_path="a.ts")

        assert result.exists_in_head is False
        assert result.reason is None

    def test_folder_outside_any_repository_is_not_a_repository(self, tmp_path: Path) -> None:
        """A workdir that git does not know reports ``not_a_repository``."""
        root: Path = tmp_path / "plain"
        root.mkdir()
        (root / "a.ts").write_bytes(b"a\n")

        result: WorkspaceHeadTextResultDAO = head_of(root=root, relative_path="a.ts")

        assert result.exists_in_head is False
        assert result.reason == "not_a_repository"

    def test_missing_git_is_not_a_repository(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without ``git`` on PATH the worktree is treated as having no repository."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"a.ts": b"a\n"})
        monkeypatch.setenv("PATH", "")

        result: WorkspaceHeadTextResultDAO = head_of(root=root, relative_path="a.ts")

        assert result.exists_in_head is False
        assert result.reason == "not_a_repository"

    def test_binary_file_sends_no_bytes(self, tmp_path: Path) -> None:
        """A NUL in the first 8 KiB marks the HEAD version binary."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"logo.bin": b"\x89PNG\x00\x01"})

        result: WorkspaceHeadTextResultDAO = head_of(root=root, relative_path="logo.bin")

        assert result.exists_in_head is True
        assert result.is_binary is True
        assert result.content_base64 is None

    def test_head_text_over_one_mebibyte_is_over_limit(self, tmp_path: Path) -> None:
        """A HEAD version larger than one frame can carry is reported, not sent."""
        root: Path = committed_repository(
            root=tmp_path / "repo", files={"big.txt": b"a" * (HEAD_TEXT_MAX_BYTES + 1)}
        )

        result: WorkspaceHeadTextResultDAO = head_of(root=root, relative_path="big.txt")

        assert result.exists_in_head is True
        assert result.reason == "over_limit"
        assert result.content_base64 is None

    def test_path_with_spaces(self, tmp_path: Path) -> None:
        """A path with spaces is one argument, never split by a shell."""
        root: Path = committed_repository(root=tmp_path / "repo", files={"my file.ts": b"spaced\n"})

        assert text_of(result=head_of(root=root, relative_path="my file.ts")) == "spaced\n"

    def test_workdir_below_the_repository_root_reads_its_own_file(self, tmp_path: Path) -> None:
        """``HEAD:./path`` is read from the workdir, not from the root's file of the same name."""
        repository: Path = committed_repository(
            root=tmp_path / "repo", files={"a.ts": b"root\n", "packages/app/a.ts": b"nested\n"}
        )

        result: WorkspaceHeadTextResultDAO = head_of(root=repository / "packages/app", relative_path="a.ts")

        assert text_of(result=result) == "nested\n"

    def test_runs_git_show_from_the_workdir_with_the_three_second_timeout(self, tmp_path: Path) -> None:
        """The command is an argv list reading ``HEAD:./<path>`` in the workdir, never through a shell."""
        runner: RecordingGitRunner = RecordingGitRunner()

        read_head_text(root=tmp_path, relative_path="src/a.ts", runner=runner)

        assert runner.calls == [
            (
                ["git", "show", "--no-ext-diff", "--no-textconv", "HEAD:./src/a.ts"],
                tmp_path,
                GIT_SHOW_TIMEOUT_SECONDS,
            )
        ]

    def test_a_git_that_does_not_answer_in_time_is_refused(self, tmp_path: Path) -> None:
        """A timed-out command becomes a refusal with its own message, so the request still answers."""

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
            read_head_text(root=tmp_path, relative_path="a.ts", runner=SlowGitRunner())

        assert refusal.value.error.code == "internal_error"


class TestSubprocessGitRunner:
    """The real adapter closes stdin and stops a child that outlives its timeout."""

    def test_child_sees_a_closed_stdin(self, tmp_path: Path) -> None:
        """A child that reads stdin gets end of input at once instead of waiting for the helper's pipe."""
        output: GitCommandOutput = SubprocessGitRunner().run(
            argv=[sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"],
            cwd=tmp_path,
            timeout_seconds=GIT_SHOW_TIMEOUT_SECONDS,
        )

        assert output.returncode == 0
        assert output.stdout.strip() == b"0"

    def test_child_over_its_timeout_is_stopped(self, tmp_path: Path) -> None:
        """The timeout is honoured: the run raises instead of waiting for the child."""
        with pytest.raises(subprocess.TimeoutExpired):
            SubprocessGitRunner().run(
                argv=[sys.executable, "-c", "import time; time.sleep(10)"], cwd=tmp_path, timeout_seconds=0.2
            )


class TestWorkspaceHeadTextService:
    """``WorkspaceFileService.head_text`` confines the path to the session's worktree first."""

    async def test_reads_head_text_of_a_session_file(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A path inside the worktree answers with its HEAD version, by its normalised path."""
        committed_repository(root=tmp_path / "w", files={"src/a.ts": b"committed\n"})
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )

        result: WorkspaceHeadTextResultDAO = await workspace.service.head_text(
            payload=WorkspaceHeadTextPayloadDAO(session_id=workspace.session_id, path="./src/a.ts")
        )

        assert result.path == "src/a.ts"
        assert text_of(result=result) == "committed\n"

    async def test_reads_a_file_deleted_from_the_working_tree(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
    ) -> None:
        """A tracked file removed from disk still has its HEAD version."""
        committed_repository(root=tmp_path / "w", files={"gone.ts": b"was here\n"})
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )
        (workspace.root / "gone.ts").unlink()

        result: WorkspaceHeadTextResultDAO = await workspace.service.head_text(
            payload=WorkspaceHeadTextPayloadDAO(session_id=workspace.session_id, path="gone.ts")
        )

        assert text_of(result=result) == "was here\n"

    @pytest.mark.parametrize(
        ("raw_path", "code"),
        [
            ("../outside.ts", "path_outside_worktree"),
            ("/etc/hosts", "path_outside_worktree"),
            (".git/config", "path_invalid"),
        ],
    )
    async def test_confinement_applies(
        self, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path, raw_path: str, code: str
    ) -> None:
        """Paths outside the worktree and inside ``.git`` are refused before git runs."""
        committed_repository(root=tmp_path / "w", files={"a.ts": b"a\n"})
        workspace: WorkspaceUnderTest = await build_workspace(
            history_store=session_history_store, root=tmp_path / "w"
        )

        with pytest.raises(DesktopRequestError) as refusal:
            await workspace.service.head_text(
                payload=WorkspaceHeadTextPayloadDAO(session_id=workspace.session_id, path=raw_path)
            )

        assert refusal.value.error.code == code
