"""Bounded, non-interactive Git operations for project worktrees."""

import asyncio
import os
import shutil
import signal
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from src.desktop.project_folders.model import ProjectFolder

WORKTREE_GIT_DEADLINE_SECONDS = 180.0
GIT_OUTPUT_LIMIT_BYTES = 65_536
GIT_TERMINATE_GRACE_SECONDS = 2.0


class PrimaryCheckout(BaseModel):
    """Identity and base commit of a primary checkout."""

    model_config = ConfigDict(frozen=True)
    top_level: Path
    git_dir: Path
    common_dir: Path
    head_commit: str


class WorktreeCheckoutRefused(Exception):
    """A checkout cannot safely be used for a worktree."""

    def __init__(self, *, problem: str) -> None:
        """Retain the safe problem code."""
        self.problem = problem
        super().__init__(problem)


class ProjectWorktreeGit:
    """Own Git processes, their bounded output and their process groups."""

    def __init__(self, *, git_executable: Path | None = None) -> None:
        """Select the Git executable, allowing a test wrapper."""
        self._git = str(git_executable) if git_executable else shutil.which("git")

    async def _run(self, *, cwd: Path, args: list[str], deadline: float) -> tuple[int, str]:
        """Run and reap a process within the shared deadline."""
        if not self._git:
            raise WorktreeCheckoutRefused(problem="git_unavailable")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        try:
            process = await asyncio.create_subprocess_exec(
                self._git,
                "-c",
                "core.hooksPath=/dev/null",
                *args,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            raise WorktreeCheckoutRefused(problem="git_unavailable") from error

        async def collect() -> bytes:
            assert process.stdout is not None
            output = bytearray()
            while chunk := await process.stdout.read(8192):
                output.extend(chunk[: max(0, GIT_OUTPUT_LIMIT_BYTES - len(output))])
            await process.wait()
            return bytes(output)

        try:
            output = await asyncio.wait_for(
                collect(), timeout=max(0, deadline - asyncio.get_running_loop().time())
            )
        except (TimeoutError, asyncio.CancelledError):
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            # The group may still contain descendants after its leader exits.
            await asyncio.sleep(GIT_TERMINATE_GRACE_SECONDS)
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
            raise
        return process.returncode or 0, output.decode("utf-8", errors="replace").strip()

    async def read_primary_checkout(self, *, project_home: Path, deadline: float) -> PrimaryCheckout:
        """Resolve and validate a primary checkout and its current commit.

        Args:
            project_home (Path): Candidate primary checkout.
            deadline (float): Event-loop time by which Git must finish.

        Returns:
            PrimaryCheckout: Top level, Git directories and the HEAD commit.

        Raises:
            WorktreeCheckoutRefused: The folder is missing, not a primary Git checkout, or has an unborn HEAD.
        """
        if not project_home.is_dir():
            raise WorktreeCheckoutRefused(problem="project_home_unavailable")
        code, top = await self._run(
            cwd=project_home, args=["rev-parse", "--show-toplevel"], deadline=deadline
        )
        if code or Path(top).resolve() != project_home:
            raise WorktreeCheckoutRefused(problem="not_a_git_checkout")
        code, git_dir = await self._run(
            cwd=project_home, args=["rev-parse", "--absolute-git-dir"], deadline=deadline
        )
        common_code, common = await self._run(
            cwd=project_home, args=["rev-parse", "--git-common-dir"], deadline=deadline
        )
        if code or common_code:
            raise WorktreeCheckoutRefused(problem="not_a_git_checkout")
        git_path = Path(git_dir).resolve()
        common_path = (project_home / common).resolve()
        if git_path != common_path:
            raise WorktreeCheckoutRefused(problem="linked_checkout")
        code, head = await self._run(
            cwd=project_home, args=["rev-parse", "--verify", "HEAD^{commit}"], deadline=deadline
        )
        if code:
            raise WorktreeCheckoutRefused(problem="unborn_head")
        return PrimaryCheckout(
            top_level=project_home, git_dir=git_path, common_dir=common_path, head_commit=head
        )

    async def has_branch(self, *, project_home: Path, branch: str, deadline: float) -> bool:
        """Check whether the named local branch exists.

        Args:
            project_home (Path): Primary checkout to ask.
            branch (str): Local branch name.
            deadline (float): Event-loop time by which Git must finish.

        Returns:
            bool: True when the branch exists.

        Raises:
            WorktreeCheckoutRefused: ``git_failed`` when Git cannot answer.
        """
        code, _ = await self._run(
            cwd=project_home,
            args=["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            deadline=deadline,
        )
        if code not in (0, 1):
            raise WorktreeCheckoutRefused(problem="git_failed")
        return code == 0

    async def is_registered_worktree(self, *, project_home: Path, folder_path: Path, deadline: float) -> bool:
        """Inspect Git's registry without relying on quoted path formatting.

        Args:
            project_home (Path): Primary checkout to ask.
            folder_path (Path): Worktree path to look for.
            deadline (float): Event-loop time by which Git must finish.

        Returns:
            bool: True when Git lists the path as a worktree.

        Raises:
            WorktreeCheckoutRefused: ``git_failed`` when Git cannot list worktrees.
        """
        code, output = await self._run(
            cwd=project_home, args=["worktree", "list", "--porcelain", "-z"], deadline=deadline
        )
        if code:
            raise WorktreeCheckoutRefused(problem="git_failed")
        return f"worktree {folder_path}" in output.split("\0")

    async def add_linked_worktree(self, *, worktree: ProjectFolder, base_commit: str, deadline: float) -> int:
        """Create a branch and linked checkout without touching the source index.

        Args:
            worktree (ProjectFolder): The reservation naming the branch, path and project home.
            base_commit (str): Commit the new branch starts from.
            deadline (float): Event-loop time by which Git must finish.

        Returns:
            int: Git's exit code; zero on success.
        """
        code, _ = await self._run(
            cwd=worktree.project_home,
            args=[
                "worktree",
                "add",
                "-b",
                str(worktree.branch),
                "--",
                str(worktree.folder_path),
                base_commit,
            ],
            deadline=deadline,
        )
        return code

    async def worktree_remove(self, *, project_home: Path, folder_path: Path, deadline: float) -> None:
        """Remove a registered worktree and its folder, forcing past uncommitted changes.

        Runs from the project home, so Git refuses a path outside its registered worktrees.

        Args:
            project_home (Path): Primary checkout the worktree belongs to.
            folder_path (Path): Recorded worktree path to remove.
            deadline (float): Shared deadline of the delete request.

        Raises:
            WorktreeCheckoutRefused: ``git_failed`` when Git cannot remove the worktree.
        """
        code, _ = await self._run(
            cwd=project_home, args=["worktree", "remove", "--force", str(folder_path)], deadline=deadline
        )
        if code:
            raise WorktreeCheckoutRefused(problem="git_failed")

    async def worktree_prune(self, *, project_home: Path, deadline: float) -> None:
        """Prune stale worktree registrations after a removal.

        Args:
            project_home (Path): Primary checkout to prune.
            deadline (float): Shared deadline of the delete request.

        Raises:
            WorktreeCheckoutRefused: ``git_failed`` when Git cannot prune.
        """
        code, _ = await self._run(cwd=project_home, args=["worktree", "prune"], deadline=deadline)
        if code:
            raise WorktreeCheckoutRefused(problem="git_failed")

    async def uncommitted_change_count(self, *, workdir: Path, deadline: float) -> int | None:
        """Count a worktree's uncommitted changes, or report that Git cannot count them.

        Args:
            workdir (Path): Worktree whose porcelain status is counted.
            deadline (float): Shared deadline of the preview request.

        Returns:
            int | None: Number of changed paths, staged or not, untracked included.
                None when the path is missing, unsafe or not a Git worktree.
        """
        if workdir.is_symlink() or not workdir.is_dir():
            return None
        code, output = await self._run(cwd=workdir, args=["status", "--porcelain=v1"], deadline=deadline)
        if code:
            return None
        return len([line for line in output.splitlines() if line.strip()])

    async def is_startable_worktree(self, *, worktree: ProjectFolder, deadline: float) -> bool:
        """Check the current checkout identity without requiring its original commit.

        Args:
            worktree (ProjectFolder): The ready worktree record.
            deadline (float): Event-loop time by which Git must finish.

        Returns:
            bool: True when the path is an owned, unlinked checkout of the recorded branch and project.
        """
        target = worktree.folder_path
        if target.is_symlink() or not target.is_dir() or target.resolve() != target:
            return False
        if target.stat().st_uid != os.getuid():
            return False
        code, project_common = await self._run(
            cwd=worktree.project_home, args=["rev-parse", "--git-common-dir"], deadline=deadline
        )
        if code:
            return False
        common = (worktree.project_home / project_common).resolve()
        for args, expected in (
            (["rev-parse", "--show-toplevel"], str(target)),
            (["symbolic-ref", "HEAD"], f"refs/heads/{worktree.branch}"),
        ):
            code, value = await self._run(cwd=target, args=args, deadline=deadline)
            if code or value != expected:
                return False
        code, target_common = await self._run(
            cwd=target, args=["rev-parse", "--git-common-dir"], deadline=deadline
        )
        return code == 0 and (target / target_common).resolve() == common

    async def verify_linked_worktree(
        self, *, worktree: ProjectFolder, checkout: PrimaryCheckout, deadline: float
    ) -> bool:
        """Verify target identity, branch, common Git directory and original commit.

        Args:
            worktree (ProjectFolder): The reservation being provisioned.
            checkout (PrimaryCheckout): The primary checkout it was created from.
            deadline (float): Event-loop time by which Git must finish.

        Returns:
            bool: True when every identity check matches.
        """
        target = worktree.folder_path
        if target.is_symlink() or not target.is_dir():
            return False
        for args, expected in (
            (["rev-parse", "--show-toplevel"], str(target)),
            (["rev-parse", "--git-common-dir"], str(checkout.common_dir)),
            (["symbolic-ref", "HEAD"], f"refs/heads/{worktree.branch}"),
            (["rev-parse", "HEAD"], checkout.head_commit),
        ):
            code, value = await self._run(cwd=target, args=args, deadline=deadline)
            if code or value != expected:
                return False
        return True
