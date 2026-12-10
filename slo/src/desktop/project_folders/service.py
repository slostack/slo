"""Project folder reservation and lookup service."""

import asyncio
import os
import re
import unicodedata
from functools import wraps
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from src.desktop.project_folders.dao import (
    CreateProjectFolderPayloadDAO,
    GetProjectFolderPayloadDAO,
    ListProjectFoldersPayloadDAO,
    ProjectFolderDAO,
    ProjectFolderLookupDAO,
    ProjectFolderPageDAO,
)
from src.desktop.project_folders.git import ProjectWorktreeGit, WorktreeCheckoutRefused, WORKTREE_GIT_DEADLINE_SECONDS
from src.desktop.project_folders.model import ProjectFolder
from src.desktop.project_folders.provisioner import (
    ProjectFolderProvisioner,
    WorkspaceDirectoryMaker,
    make_workspace_directory,
)
from src.desktop.project_folders.registry import ProjectFolderRegistry, ProjectFolderRegistryUnavailable, ProjectFolderSnapshotChanged
from src.desktop.protocol import DesktopRequestError

PROJECT_FOLDER_RESERVE_BUDGET_SECONDS: float = 2.0
"""Upper bound on the reserve-time project-home check, so a hung filesystem never holds the serial request loop."""


def default_desktop_home() -> Path:
    """Return the current user's default desktop home."""
    return Path.home() / ".slo-desktop"


def registry_errors(method):
    """Translate registry failures at the service boundary."""
    @wraps(method)
    async def wrapped(*args, **kwargs):
        try:
            return await method(*args, **kwargs)
        except ProjectFolderSnapshotChanged as error:
            raise DesktopRequestError(code="project_folder_snapshot_changed", message="The folder list changed. Read it again.") from error
        except ProjectFolderRegistryUnavailable as error:
            message = ("Another Slo helper on this node is using project folders."
                       if error.reason == "locked" else "Project folders are unavailable on this node.")
            raise DesktopRequestError(code="project_folder_unavailable", message=message) from error
    return wrapped


class ProjectFolderService:
    """Own reservation, read-back and the provisioning lane."""

    def __init__(
        self,
        *,
        registry: ProjectFolderRegistry,
        provisioner: ProjectFolderProvisioner,
        desktop_home: Path,
        clock: Callable[[], datetime],
        home_available: bool = True,
        worktree_git: ProjectWorktreeGit,
    ) -> None:
        """Bind one registry and one lane to the resolved desktop home."""
        self._registry = registry
        self._provisioner = provisioner
        self._home = desktop_home
        self._clock = clock
        self._recovered = False
        self._home_available = home_available
        self._worktree_git = worktree_git

    @classmethod
    def create(
        cls,
        *,
        desktop_home: Path,
        make_workspace_directory: WorkspaceDirectoryMaker = make_workspace_directory,
        lane_capacity: int = 8,
        workspace_deadline_seconds: float = 10.0,
        worktree_git: ProjectWorktreeGit | None = None,
        worktree_deadline_seconds: float = WORKTREE_GIT_DEADLINE_SECONDS,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> "ProjectFolderService":
        """Compose the lazy registry and background lane."""
        home_available = not desktop_home.is_symlink()
        home = Path(os.path.realpath(desktop_home))
        registry = ProjectFolderRegistry(desktop_home=home)
        git = worktree_git or ProjectWorktreeGit()
        provisioner = ProjectFolderProvisioner(
            registry=registry, desktop_home=home, make_directory=make_workspace_directory, lane_capacity=lane_capacity, workspace_deadline_seconds=workspace_deadline_seconds, worktree_git=git, worktree_deadline_seconds=worktree_deadline_seconds
        )
        return cls(registry=registry, provisioner=provisioner, desktop_home=home, clock=clock, home_available=home_available, worktree_git=git)

    @registry_errors
    async def create_folder(self, *, payload: CreateProjectFolderPayloadDAO) -> ProjectFolderDAO:
        """Replay a request or reserve and queue a new workspace."""
        home_text = payload.project_home.strip()
        raw_name = unicodedata.normalize("NFC", payload.name)
        name = " ".join(raw_name.split())
        if payload.kind == "worktree":
            name = raw_name
            if len(name) > 48 or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None:
                raise DesktopRequestError(code="invalid_request", message="Use 1–48 lowercase letters, digits and single hyphens, for example chart-legend.")
        elif any(unicodedata.category(char) == "Cc" for char in raw_name) or not self._valid_segment(name=name):
            raise DesktopRequestError(
                code="invalid_request",
                message='Use 1–80 characters. Do not start with a dot, end with a dot or space, or use / \\ : * ? " < > |.',
            )
        if (
            not home_text.startswith("/")
            or len(home_text.encode("utf-8")) > 4096
            or any(unicodedata.category(char) == "Cc" for char in home_text)
        ):
            raise DesktopRequestError(
                code="invalid_request",
                message="Enter the full path of an existing folder, starting with /. ~ is not expanded.",
            )
        await self._recover()
        existing = await self._registry.find(folder_id=payload.request_id)
        if existing is not None:
            if (existing.kind, existing.requested_project_home, existing.name) != (
                payload.kind,
                home_text,
                name,
            ):
                raise DesktopRequestError(
                    code="idempotency_conflict",
                    message="That request was already used with other values. Choose Create again.",
                )
            return ProjectFolderDAO.from_folder(folder=existing)
        try:
            project, destination, destination_exists = await asyncio.wait_for(
                asyncio.to_thread(self._inspect_project_home, home_text=home_text, kind=payload.kind, name=name),
                timeout=PROJECT_FOLDER_RESERVE_BUDGET_SECONDS,
            )
        except TimeoutError:
            raise DesktopRequestError(
                code="project_folder_unavailable", message="The project folder did not answer in time. Try again."
            ) from None
        except (OSError, ValueError):
            raise DesktopRequestError(
                code="project_folder_unavailable",
                message="That project folder does not exist on this node, or is not a folder.",
            ) from None
        if project == Path("/") or project == self._home or self._home in project.parents:
            raise DesktopRequestError(
                code="invalid_request",
                message="Choose a project folder outside ~/.slo-desktop, other than /.",
            )
        if not self._valid_segment(name=project.name):
            raise DesktopRequestError(
                code="invalid_request", message="This project folder's name cannot be used as a folder name."
            )
        if destination_exists:
            raise DesktopRequestError(
                code="project_folder_conflict",
                message="That name is already used for this project on this node. Choose another name.",
            )
        if not self._provisioner.has_capacity():
            raise DesktopRequestError(code="project_folder_busy", message="This node is already creating as many folders as it can. Try again when one finishes.")
        folder = ProjectFolder(
            folder_id=payload.request_id,
            kind=payload.kind,
            name=name,
            project_home=project,
            requested_project_home=home_text,
            folder_path=destination,
            destination_key=unicodedata.normalize("NFC", str(destination)).casefold(),
            created_at=self._clock(),
            state="creating",
            branch=f"slo/{name}" if payload.kind == "worktree" else None,
        )
        outcome, stored = await self._registry.reserve(folder=folder)
        if outcome == "request_conflict":
            raise DesktopRequestError(
                code="idempotency_conflict",
                message="That request was already used with other values. Choose Create again.",
            )
        if outcome == "destination_taken":
            raise DesktopRequestError(
                code="project_folder_conflict",
                message="That name is already used for this project on this node. Choose another name.",
            )
        if outcome == "replayed":
            assert stored is not None
            return ProjectFolderDAO.from_folder(folder=stored)
        self._provisioner.enqueue(folder=folder)
        return ProjectFolderDAO.from_folder(folder=folder)

    def _inspect_project_home(self, *, home_text: str, kind: str, name: str) -> tuple[Path, Path, bool]:
        """Resolve the home strictly and probe its destination; runs in a thread under the reserve budget.

        Args:
            home_text: Normalized absolute project-home input.
            kind: Folder kind, which selects the managed parent directory.
            name: Normalized folder name.

        Returns:
            tuple[Path, Path, bool]: Canonical home, destination, and whether the destination already exists.

        Raises:
            OSError: The home is missing, unreadable or not a directory.
        """
        project = Path(home_text).resolve(strict=True)
        if not project.is_dir():
            raise NotADirectoryError("project home is not a directory")
        destination = self._home / ("worktrees" if kind == "worktree" else "workspaces") / project.name / name
        return project, destination, os.path.lexists(destination)

    @staticmethod
    def _valid_segment(*, name: str) -> bool:
        """Check a normalized path segment against the portable workspace rules."""
        return (
            1 <= len(name) <= 80
            and len(name.encode("utf-8")) <= 255
            and not name.startswith(".")
            and not name.endswith((".", " "))
            and not any(char in '/\\:*?"<>|' or unicodedata.category(char) == "Cc" for char in name)
        )

    async def _recover(self) -> None:
        """Queue unfinished reservations on the first successful registry use."""
        if not self._home_available:
            raise DesktopRequestError(code="project_folder_unavailable", message="Project folders are unavailable on this node.")
        if not self._recovered:
            folders = await self._registry.list_creating()
            self._provisioner.enqueue_recovery(folders=folders)
            self._recovered = True

    @registry_errors
    async def get_folder(self, *, payload: GetProjectFolderPayloadDAO) -> ProjectFolderLookupDAO:
        """Return the current record, including terminal failures."""
        await self._recover()
        folder = await self._registry.find(folder_id=payload.folder_id)
        return ProjectFolderLookupDAO(folder=ProjectFolderDAO.from_folder(folder=folder) if folder else None)

    @registry_errors
    async def get_startable_folder(self, *, payload: GetProjectFolderPayloadDAO) -> ProjectFolderDAO:
        """Recheck a ready folder on the owning node before starting a session."""
        await self._recover()
        folder = await self._registry.find(folder_id=payload.folder_id)
        try:
            if folder is None or folder.state != "ready":
                raise ValueError("folder not ready")
            path = folder.folder_path
            if path.is_symlink() or not path.is_dir() or path.resolve() != path or path.stat().st_uid != os.getuid():
                raise ValueError("folder unavailable")
            if folder.kind == "worktree":
                deadline = asyncio.get_running_loop().time() + 10.0
                if not await self._worktree_git.is_startable_worktree(worktree=folder, deadline=deadline):
                    raise ValueError("worktree unavailable")
        except (OSError, TimeoutError, ValueError, WorktreeCheckoutRefused):
            raise DesktopRequestError(code="project_folder_unavailable", message="That project folder is unavailable on this node.") from None
        return ProjectFolderDAO.from_folder(folder=folder)

    @registry_errors
    async def list_page(self, *, payload: ListProjectFoldersPayloadDAO) -> ProjectFolderPageDAO:
        """Return a bounded registry snapshot page."""
        await self._recover()
        revision, folders, next_id = await self._registry.list_page(
            after_folder_id=payload.after_folder_id, revision=payload.revision
        )
        return ProjectFolderPageDAO(
            revision=revision,
            folders=[ProjectFolderDAO.from_folder(folder=folder) for folder in folders],
            next_after_folder_id=next_id,
        )

    async def close(self) -> None:
        """Stop effects before closing their registry."""
        await self._provisioner.close()
        await self._registry.close()
