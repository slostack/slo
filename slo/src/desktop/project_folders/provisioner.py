"""Single background lane for workspace directory creation."""

import asyncio
import logging
import os
import stat
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, ConfigDict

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
        self, *, registry: ProjectFolderRegistry, desktop_home: Path, make_directory: WorkspaceDirectoryMaker, lane_capacity: int = 8, workspace_deadline_seconds: float = 10.0
    ) -> None:
        """Bind the effect and registry to this helper's lifetime."""
        self._registry = registry
        self._home = desktop_home
        self._make_directory = make_directory
        self._queue: asyncio.Queue[ProjectFolder] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._capacity = lane_capacity
        self._deadline = workspace_deadline_seconds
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
        while True:
            folder = await self._queue.get()
            try:
                if str(folder.folder_id) in self._recovery_ids:
                    self._recovery_ids.discard(str(folder.folder_id))
                    exists = await asyncio.to_thread(os.path.lexists, folder.folder_path)
                    await self._registry.finish(folder_id=folder.folder_id,
                                                state="needs_attention" if exists else "failed",
                                                problem="helper_restarted")
                    continue
                try:
                    target = WorkspaceDirectoryTarget(
                        desktop_home=self._home, project_name=folder.project_name, name=folder.name
                    )
                    await asyncio.wait_for(asyncio.to_thread(self._make_directory, target), timeout=self._deadline)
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

    async def close(self) -> None:
        """Cancel and join the lane, leaving unfinished rows for recovery."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
