"""Single background lane for workspace directory creation."""

import asyncio
import logging
import os
import stat
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, ConfigDict

from src.desktop.project_folders.git import ProjectWorktreeGit, WorktreeCheckoutRefused
from src.desktop.project_folders.model import ProjectFolder
from src.desktop.project_folders.registry import ProjectFolderRegistry


class WorkspaceDirectoryTarget(BaseModel):
    """Managed workspace location passed to the directory effect."""

    model_config = ConfigDict(frozen=True)
    desktop_home: Path
    project_name: str
    name: str


logger = logging.getLogger(__name__)

WorkspaceDirectoryMaker = Callable[[WorkspaceDirectoryTarget], None]


class WorkspaceEffectUnverified(Exception):
    """The destination was created but cannot be verified safely."""


def make_workspace_directory(target: WorkspaceDirectoryTarget) -> None:
    """Create the destination without following managed-directory symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(target.desktop_home, flags)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise PermissionError("desktop home has another owner")
        for segment in ("workspaces", target.project_name):
            try:
                os.mkdir(segment, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(segment, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if os.fstat(fd).st_uid != os.getuid():
                raise PermissionError("managed directory has another owner")
        os.mkdir(target.name, mode=0o700, dir_fd=fd)
        try:
            destination = os.stat(target.name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(destination.st_mode) or destination.st_uid != os.getuid():
                raise WorkspaceEffectUnverified()
        except OSError as error:
            raise WorkspaceEffectUnverified() from error
    finally:
        os.close(fd)


class ProjectFolderProvisioner:
    """Run queued workspace effects serially outside the request loop."""

    def __init__(
        self, *, registry: ProjectFolderRegistry, desktop_home: Path, make_directory: WorkspaceDirectoryMaker, worktree_git: ProjectWorktreeGit, worktree_deadline_seconds: float, lane_capacity: int = 8, workspace_deadline_seconds: float = 10.0
    ) -> None:
        """Bind the effect and registry to this helper's lifetime."""
        self._registry = registry
        self._home = desktop_home
        self._make_directory = make_directory
        self._queue: asyncio.Queue[ProjectFolder] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._capacity = lane_capacity
        self._deadline = workspace_deadline_seconds
        self._worktree_git = worktree_git
        self._worktree_deadline = worktree_deadline_seconds
        self._pending = 0
        self._recovery_ids: set[str] = set()

    def has_capacity(self) -> bool:
        """Return whether a new reservation fits in the lane."""
        return self._pending < self._capacity

    def enqueue_recovery(self, *, folders: list[ProjectFolder]) -> None:
        """Queue interrupted jobs before accepting new work."""
        for folder in folders:
            self._recovery_ids.add(str(folder.folder_id))
            self.enqueue(folder=folder)

    def enqueue(self, *, folder: ProjectFolder) -> None:
        """Queue a reserved folder and start the single worker if needed."""
        self._pending += 1
        self._queue.put_nowait(folder)
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        """Process the lane until shutdown."""
        lane: asyncio.Task[None] | None = asyncio.current_task()
        assert lane is not None
        while True:
            # Re-raise a swallowed shutdown cancellation between jobs, without interrupting cleanup.
            if lane.cancelling():
                raise asyncio.CancelledError
            folder = await self._queue.get()
            try:
                if str(folder.folder_id) in self._recovery_ids:
                    self._recovery_ids.discard(str(folder.folder_id))
                    if folder.kind == "worktree":
                        await self._finish_unverified_worktree(folder=folder, problem="helper_restarted")
                    else:
                        exists = await asyncio.to_thread(os.path.lexists, folder.folder_path)
                        await self._registry.finish(folder_id=folder.folder_id,
                                                    state="needs_attention" if exists else "failed",
                                                    problem="helper_restarted")
                    continue
                if folder.kind == "worktree":
                    await self._create_worktree(folder=folder)
                    continue
                try:
                    target = WorkspaceDirectoryTarget(
                        desktop_home=self._home, project_name=folder.project_name, name=folder.name
                    )
                    # On Python 3.11, wait_for can swallow cancellation when its child finishes.
                    async with asyncio.timeout(delay=self._deadline):
                        await asyncio.to_thread(self._make_directory, target)
                except WorkspaceEffectUnverified:
                    await self._registry.finish(
                        folder_id=folder.folder_id, state="needs_attention", problem="effect_unverified"
                    )
                except TimeoutError:
                    await self._registry.finish(
                        folder_id=folder.folder_id, state="needs_attention", problem="deadline_exceeded"
                    )
                except FileExistsError:
                    await self._registry.finish(
                        folder_id=folder.folder_id, state="failed", problem="destination_occupied"
                    )
                except OSError:
                    await self._registry.finish(
                        folder_id=folder.folder_id, state="failed", problem="desktop_home_unavailable"
                    )
                else:
                    await self._registry.finish(folder_id=folder.folder_id, state="ready")
            except Exception as error:
                logger.error(
                    "Workspace job failed: folder_id=%s error_type=%s", folder.folder_id, type(error).__name__
                )
            finally:
                self._pending -= 1
                self._queue.task_done()

    async def _create_worktree(self, *, folder: ProjectFolder) -> None:
        """Run the Git job in the lane and persist its outcome."""
        deadline = asyncio.get_running_loop().time() + self._worktree_deadline
        try:
            checkout = await self._worktree_git.read_primary_checkout(project_home=folder.project_home, deadline=deadline)
            assert folder.branch is not None
            if await self._worktree_git.has_branch(project_home=folder.project_home, branch=folder.branch, deadline=deadline):
                raise WorktreeCheckoutRefused(problem="branch_exists")
            await asyncio.to_thread(self._prepare_worktree_parents, folder=folder)
            if os.path.lexists(folder.folder_path):
                raise WorktreeCheckoutRefused(problem="destination_occupied")
            code = await self._worktree_git.add_linked_worktree(worktree=folder, base_commit=checkout.head_commit, deadline=deadline)
            verified = code == 0 and await self._worktree_git.verify_linked_worktree(worktree=folder, checkout=checkout, deadline=deadline)
            if not verified:
                await self._finish_unverified_worktree(folder=folder, problem="git_failed" if code else "effect_unverified")
                return
            await self._registry.finish(folder_id=folder.folder_id, state="ready", base_commit=checkout.head_commit)
        except WorktreeCheckoutRefused as error:
            await self._registry.finish(folder_id=folder.folder_id, state="failed", problem=error.problem)
        except TimeoutError:
            await self._finish_unverified_worktree(folder=folder, problem="deadline_exceeded")
        except OSError:
            await self._registry.finish(folder_id=folder.folder_id, state="failed", problem="desktop_home_unavailable")

    async def _finish_unverified_worktree(self, *, folder: ProjectFolder, problem: str) -> None:
        """Inspect all possible Git effects before classifying an incomplete job."""
        try:
            deadline = asyncio.get_running_loop().time() + 10.0
            assert folder.branch is not None
            target_exists = await asyncio.to_thread(os.path.lexists, folder.folder_path)
            branch_exists = await self._worktree_git.has_branch(project_home=folder.project_home, branch=folder.branch, deadline=deadline)
            registered = await self._worktree_git.is_registered_worktree(project_home=folder.project_home, folder_path=folder.folder_path, deadline=deadline)
            effects_present = target_exists or branch_exists or registered
        except (OSError, TimeoutError, WorktreeCheckoutRefused):
            effects_present = True
        state = "needs_attention" if effects_present else "failed"
        if effects_present and problem == "git_failed":
            problem = "effect_unverified"
        await self._registry.finish(folder_id=folder.folder_id, state=state, problem=problem)

    def _prepare_worktree_parents(self, *, folder: ProjectFolder) -> None:
        """Create managed parents without following links or crossing owners."""
        fd = os.open(self._home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(fd).st_uid != os.getuid():
                raise PermissionError("desktop home has another owner")
            for segment in ("worktrees", folder.project_name):
                try:
                    os.mkdir(segment, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(segment, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
                if os.fstat(fd).st_uid != os.getuid():
                    raise PermissionError("managed directory has another owner")
        finally:
            os.close(fd)

    async def close(self) -> None:
        """Cancel and join the lane, which rechecks cancellation before taking another job."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
