"""Project folder reservation, lookup and deletion service."""

import asyncio
import os
import re
import unicodedata
from functools import wraps
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from uuid import UUID

from config.logger import log_warning
from src.desktop.project_folders.dao import (
    CheckedProjectFolderDAO,
    CheckProjectFolderPayloadDAO,
    CreateProjectFolderPayloadDAO,
    GetProjectFolderPayloadDAO,
    ListProjectFoldersPayloadDAO,
    ProjectFolderDAO,
    ProjectFolderDeletionDAO,
    ProjectFolderDeletionPreviewDAO,
    ProjectFolderLookupDAO,
    ProjectFolderPageDAO,
)
from src.desktop.project_folders.existing_folder import (
    PROJECT_FOLDER_RESERVE_BUDGET_SECONDS,
    ExistingFolderRule,
)
from src.desktop.project_folders.git import (
    ProjectWorktreeGit,
    WorktreeCheckoutRefused,
    WORKTREE_GIT_DEADLINE_SECONDS,
)
from src.desktop.project_folders.model import ProjectFolder
from src.desktop.project_folders.provisioner import (
    ProjectFolderProvisioner,
    WorkspaceDirectoryMaker,
    make_workspace_directory,
)
from src.desktop.project_folders.registry import (
    ProjectFolderRegistry,
    ProjectFolderRegistryUnavailable,
    ProjectFolderSnapshotChanged,
)
from src.desktop.protocol import DesktopRequestError
from src.desktop.sessions.dao import LocalSessionSummaryDAO
from src.desktop.sessions.deleter import SessionDeleter
from src.utils.tree_removal import remove_tree_without_following_links

PROJECT_FOLDER_DELETE_BUDGET_SECONDS: float = 30.0
"""Upper bound on one folder deletion's Git and filesystem effects."""

PROJECT_FOLDER_PREVIEW_BUDGET_SECONDS: float = 10.0
"""Upper bound on the preview's uncommitted-change count, so a slow worktree never holds the request loop."""


def default_desktop_home() -> Path:
    """Return the current user's default desktop home.

    Returns:
        Path: ``~/.slo-desktop``.
    """
    return Path.home() / ".slo-desktop"


def registry_errors(method):
    """Translate registry failures at the service boundary.

    Args:
        method (Callable): An async service method.

    Returns:
        Callable: The method, raising ``DesktopRequestError`` for registry failures.

    Raises:
        DesktopRequestError: Raised by the wrapped method, ``project_folder_snapshot_changed`` or
            ``project_folder_unavailable``, when the registry reports the matching failure.
    """

    @wraps(method)
    async def wrapped(*args, **kwargs):
        try:
            return await method(*args, **kwargs)
        except ProjectFolderSnapshotChanged as error:
            raise DesktopRequestError(
                code="project_folder_snapshot_changed", message="The folder list changed. Read it again."
            ) from error
        except ProjectFolderRegistryUnavailable as error:
            message = (
                "Another Slo helper on this node is using project folders."
                if error.reason == "locked"
                else "Project folders are unavailable on this node."
            )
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
        session_deleter: SessionDeleter | None = None,
    ) -> None:
        """Bind one registry, one lane and the deletion collaborators to the resolved desktop home.

        Args:
            registry (ProjectFolderRegistry): Durable record of project folders.
            provisioner (ProjectFolderProvisioner): Creates workspace and worktree folders.
            desktop_home (Path): Desktop home; resolved with ``realpath`` before use.
            clock (Callable[[], datetime]): Source of the current time.
            home_available (bool): False when project folders are unavailable on this node.
            worktree_git (ProjectWorktreeGit): Git operations for worktree folders.
            session_deleter (SessionDeleter | None): Deletes a folder's sessions; built lazily when None.
        """
        self._registry = registry
        self._provisioner = provisioner
        self._home = desktop_home
        self._clock = clock
        self._recovered = False
        self._home_available = home_available
        self._worktree_git = worktree_git
        self._session_deleter = session_deleter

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
        session_deleter: SessionDeleter | None = None,
    ) -> "ProjectFolderService":
        """Compose the lazy registry and background lane.

        Args:
            desktop_home (Path): Desktop home; a symlinked home makes project folders unavailable.
            make_workspace_directory (WorkspaceDirectoryMaker): Creates workspace directories.
            lane_capacity (int): Maximum queued provisioning jobs.
            workspace_deadline_seconds (float): Deadline for creating one workspace directory.
            worktree_git (ProjectWorktreeGit | None): Git runner; defaults to the real one.
            worktree_deadline_seconds (float): Deadline for one worktree's Git steps.
            clock (Callable[[], datetime]): Source of creation timestamps.
            session_deleter (SessionDeleter | None): Session authority for folder deletion.

        Returns:
            ProjectFolderService: The composed service.
        """
        home_available = not desktop_home.is_symlink()
        home = Path(os.path.realpath(desktop_home))
        registry = ProjectFolderRegistry(desktop_home=home)
        git = worktree_git or ProjectWorktreeGit()
        provisioner = ProjectFolderProvisioner(
            registry=registry,
            desktop_home=home,
            make_directory=make_workspace_directory,
            lane_capacity=lane_capacity,
            workspace_deadline_seconds=workspace_deadline_seconds,
            worktree_git=git,
            worktree_deadline_seconds=worktree_deadline_seconds,
        )
        return cls(
            registry=registry,
            provisioner=provisioner,
            desktop_home=home,
            clock=clock,
            home_available=home_available,
            worktree_git=git,
            session_deleter=session_deleter,
        )

    @registry_errors
    async def create_folder(self, *, payload: CreateProjectFolderPayloadDAO) -> ProjectFolderDAO:
        """Replay a request or reserve and queue a new workspace.

        Args:
            payload (CreateProjectFolderPayloadDAO): Folder id, kind, name and project home.

        Returns:
            ProjectFolderDAO: The current or replayed reservation.

        Raises:
            DesktopRequestError: ``invalid_request`` for a bad name or project home;
                ``idempotency_conflict`` when the id was used for a different request;
                ``project_folder_conflict`` when the destination is taken;
                ``project_folder_busy`` when the lane is full; ``project_folder_unavailable`` when the
                registry or project home is unavailable.
        """
        raw_name = unicodedata.normalize("NFC", payload.name)
        name = " ".join(raw_name.split())
        if payload.kind == "worktree":
            name = raw_name
            if len(name) > 48 or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None:
                raise DesktopRequestError(
                    code="invalid_request",
                    message="Use 1–48 lowercase letters, digits and single hyphens, for example chart-legend.",
                )
        elif any(unicodedata.category(char) == "Cc" for char in raw_name) or not self._valid_segment(
            name=name
        ):
            raise DesktopRequestError(
                code="invalid_request",
                message='Use 1–80 characters. Do not start with a dot, end with a dot or space, or use / \\ : * ? " < > |.',
            )
        home_text = ExistingFolderRule.normalized(text=payload.project_home)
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
                asyncio.to_thread(
                    self._inspect_project_home, home_text=home_text, kind=payload.kind, name=name
                ),
                timeout=PROJECT_FOLDER_RESERVE_BUDGET_SECONDS,
            )
        except TimeoutError:
            raise DesktopRequestError(
                code="project_folder_unavailable",
                message="The project folder did not answer in time. Try again.",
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
            raise DesktopRequestError(
                code="project_folder_busy",
                message="This node is already creating as many folders as it can. Try again when one finishes.",
            )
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

    async def check_folder(self, *, payload: CheckProjectFolderPayloadDAO) -> CheckedProjectFolderDAO:
        """Answer whether a typed absolute path is an existing folder this node can work in.

        The check reads; it never creates, and it touches no registry. A folder a session can
        run in needs read and execute access, so the rule resolves with ``require_access=True``.

        Args:
            payload (CheckProjectFolderPayloadDAO): The typed path.

        Returns:
            CheckedProjectFolderDAO: The canonical path, symlinks resolved.

        Raises:
            DesktopRequestError: ``invalid_request`` for a bad shape, or
                ``project_folder_unavailable`` with one of the fixed folder-check messages.
        """
        home_text = ExistingFolderRule.normalized(text=payload.path)
        project = await ExistingFolderRule.resolve(text=home_text, require_access=True)
        return CheckedProjectFolderDAO(folder_path=str(project))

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
        project = ExistingFolderRule.resolved(text=home_text, require_access=False)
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
            raise DesktopRequestError(
                code="project_folder_unavailable", message="Project folders are unavailable on this node."
            )
        if not self._recovered:
            folders = await self._registry.list_creating()
            self._provisioner.enqueue_recovery(folders=folders)
            self._recovered = True

    @registry_errors
    async def get_folder(self, *, payload: GetProjectFolderPayloadDAO) -> ProjectFolderLookupDAO:
        """Return the current record, including terminal failures.

        Args:
            payload (GetProjectFolderPayloadDAO): The folder id.

        Returns:
            ProjectFolderLookupDAO: The folder, or None inside the lookup when unknown.

        Raises:
            DesktopRequestError: ``project_folder_unavailable`` when project folders cannot be used on this node.
        """
        await self._recover()
        folder = await self._registry.find(folder_id=payload.folder_id)
        return ProjectFolderLookupDAO(folder=ProjectFolderDAO.from_folder(folder=folder) if folder else None)

    @registry_errors
    async def get_startable_folder(self, *, payload: GetProjectFolderPayloadDAO) -> ProjectFolderDAO:
        """Recheck a ready folder on the owning node before starting a session.

        Args:
            payload (GetProjectFolderPayloadDAO): The folder id.

        Returns:
            ProjectFolderDAO: The folder, verified as ready, owned and (for worktrees) still registered.

        Raises:
            DesktopRequestError: ``project_folder_unavailable`` when the folder is unknown, not ready,
                missing, a link, not owned by this user, or no longer a valid worktree.
        """
        await self._recover()
        folder = await self._registry.find(folder_id=payload.folder_id)
        try:
            if folder is None or folder.state != "ready":
                raise ValueError("folder not ready")
            path = folder.folder_path
            if (
                path.is_symlink()
                or not path.is_dir()
                or path.resolve() != path
                or path.stat().st_uid != os.getuid()
            ):
                raise ValueError("folder unavailable")
            if folder.kind == "worktree":
                deadline = asyncio.get_running_loop().time() + PROJECT_FOLDER_PREVIEW_BUDGET_SECONDS
                if not await self._worktree_git.is_startable_worktree(worktree=folder, deadline=deadline):
                    raise ValueError("worktree unavailable")
        except (
            OSError,
            RuntimeError,
            TimeoutError,
            ValueError,
            WorktreeCheckoutRefused,
        ):  # RuntimeError: symlink loop
            raise DesktopRequestError(
                code="project_folder_unavailable", message="That project folder is unavailable on this node."
            ) from None
        return ProjectFolderDAO.from_folder(folder=folder)

    @registry_errors
    async def list_page(self, *, payload: ListProjectFoldersPayloadDAO) -> ProjectFolderPageDAO:
        """Return a bounded registry snapshot page.

        Args:
            payload (ListProjectFoldersPayloadDAO): Optional cursor and the snapshot revision it belongs to.

        Returns:
            ProjectFolderPageDAO: Up to fifty folders, the revision and the next cursor.

        Raises:
            DesktopRequestError: ``project_folder_snapshot_changed`` when the revision is stale;
                ``project_folder_unavailable`` when project folders cannot be used on this node.
        """
        await self._recover()
        revision, folders, next_id = await self._registry.list_page(
            after_folder_id=payload.after_folder_id, revision=payload.revision
        )
        return ProjectFolderPageDAO(
            revision=revision,
            folders=[ProjectFolderDAO.from_folder(folder=folder) for folder in folders],
            next_after_folder_id=next_id,
        )

    @registry_errors
    async def delete_folder_preview(
        self, *, payload: GetProjectFolderPayloadDAO
    ) -> ProjectFolderDeletionPreviewDAO:
        """Describe what deleting one folder would do, without changing anything.

        Args:
            payload (GetProjectFolderPayloadDAO): The folder id.

        Returns:
            ProjectFolderDeletionPreviewDAO: The folder, its sessions, which are running, and a
                worktree's uncommitted change count.

        Raises:
            DesktopRequestError: ``project_folder_not_found`` for an unknown id;
                ``project_folder_busy`` while the folder is creating or failed;
                ``project_folder_unavailable`` when the recorded path is not a safe managed path or
                project folders are unavailable.
        """
        await self._recover()
        folder = await self._deletable_folder_or_raise(folder_id=payload.folder_id)
        await self._ensure_safe_folder_path(folder=folder)
        sessions: list[LocalSessionSummaryDAO] = await self._list_sessions()
        session_ids: list[str] = await self._deleter().sessions_in_folder(
            folder_path=folder.folder_path, sessions=sessions
        )
        uncommitted: int | None = None
        if folder.kind == "worktree":
            deadline = asyncio.get_running_loop().time() + PROJECT_FOLDER_PREVIEW_BUDGET_SECONDS
            uncommitted = await self._worktree_git.uncommitted_change_count(
                workdir=folder.folder_path, deadline=deadline
            )
        return ProjectFolderDeletionPreviewDAO(
            folder_id=folder.folder_id,
            kind=folder.kind,
            name=folder.name,
            folder_path=str(folder.folder_path),
            branch=folder.branch,
            uncommitted_changes=uncommitted,
            session_ids=session_ids,
            running_session_ids=SessionDeleter.running_session_ids(
                sessions=sessions, session_ids=session_ids
            ),
        )

    @registry_errors
    async def delete_folder(
        self, *, payload: GetProjectFolderPayloadDAO, delete_sessions: bool
    ) -> ProjectFolderDeletionDAO:
        """Delete one folder's effects and registry row, optionally its sessions too.

        Only ``ready`` and ``needs_attention`` folders are deletable. A folder still ``creating``
        is mid-provisioning and refuses with ``project_folder_busy``; a ``failed`` folder has no
        effects to delete and refuses the same way, matching its dismiss flow.

        Args:
            payload (GetProjectFolderPayloadDAO): The folder id.
            delete_sessions (bool): Also delete the folder's sessions, after the folder is removed.

        Returns:
            ProjectFolderDeletionDAO: The folder id and the session ids actually deleted.

        Raises:
            DesktopRequestError: ``project_folder_not_found`` for an unknown id;
                ``project_folder_busy`` while creating or failed;
                ``project_folder_unavailable`` when the recorded path is not a safe managed path, the
                filesystem refuses removal, or project folders are unavailable;
                ``session_is_running`` while any folder session is live or headless;
                ``git_failed`` when a worktree cannot be removed.
        """
        await self._recover()
        folder = await self._deletable_folder_or_raise(folder_id=payload.folder_id)
        await self._ensure_safe_folder_path(folder=folder)
        sessions: list[LocalSessionSummaryDAO] = await self._list_sessions()
        session_ids: list[str] = await self._deleter().sessions_in_folder(
            folder_path=folder.folder_path, sessions=sessions
        )
        running: list[str] = SessionDeleter.running_session_ids(sessions=sessions, session_ids=session_ids)
        if running:
            raise DesktopRequestError(
                code="session_is_running",
                message="A session in this folder is running. Stop it first.",
            )
        await self._remove_folder_effects(folder=folder)
        await self._registry.remove(folder_id=folder.folder_id)
        deleted_session_ids: list[str] = []
        if delete_sessions:
            deleted_session_ids = await self._delete_folder_sessions(
                session_ids=session_ids, sessions=sessions
            )
        return ProjectFolderDeletionDAO(folder_id=folder.folder_id, deleted_session_ids=deleted_session_ids)

    async def _deletable_folder_or_raise(self, *, folder_id: UUID) -> ProjectFolder:
        """Return one folder when its state allows deletion.

        Args:
            folder_id (UUID): Reservation id from the request payload.

        Returns:
            ProjectFolder: A folder in state ``ready`` or ``needs_attention``.

        Raises:
            DesktopRequestError: ``project_folder_not_found`` when unknown,
                ``project_folder_busy`` when creating or failed.
        """
        folder: ProjectFolder | None = await self._registry.find(folder_id=folder_id)
        if folder is None:
            raise DesktopRequestError(
                code="project_folder_not_found", message="That project folder does not exist on this node."
            )
        if folder.state not in ("ready", "needs_attention"):
            raise DesktopRequestError(
                code="project_folder_busy",
                message="That project folder is still being created. Try again when it finishes.",
            )
        return folder

    async def _ensure_safe_folder_path(self, *, folder: ProjectFolder) -> None:
        """Refuse to delete any recorded path that escapes its managed root.

        The path is deleted exactly as the registry recorded it, never resolved. A path whose
        real location differs from its text reaches outside through a symlink at the path or one
        of its parents. Either kind must be a direct child of the root the launcher creates it
        under, ``<desktop home>/{workspaces|worktrees}/<project>``, so neither another registered
        Git worktree nor the project root itself can be named. A worktree additionally keeps Git's
        own refusal: ``git worktree remove`` accepts only registered worktrees.

        Args:
            folder (ProjectFolder): Folder whose recorded path is checked.

        Raises:
            DesktopRequestError: ``project_folder_unavailable``; nothing is deleted.
        """
        recorded: Path = folder.folder_path
        resolved: str = await asyncio.to_thread(os.path.realpath, recorded)
        if resolved != str(recorded):
            raise DesktopRequestError(
                code="project_folder_unavailable",
                message="That project folder's path cannot be deleted safely.",
            )
        kind_root: str = "worktrees" if folder.kind == "worktree" else "workspaces"
        managed_root: Path = self._home / kind_root / folder.project_name
        if recorded.parent != managed_root or recorded.name in ("", ".", ".."):
            raise DesktopRequestError(
                code="project_folder_unavailable",
                message="That project folder's path cannot be deleted safely.",
            )

    async def _remove_folder_effects(self, *, folder: ProjectFolder) -> None:
        """Remove one folder's on-disk effects within the shared delete budget.

        A worktree is removed through Git from its project home, so Git owns the safety rule for
        its registered worktrees; its branch is kept. A workspace tree is removed without ever
        following a symlink. A path that is already gone is a no-op.

        Args:
            folder (ProjectFolder): Folder whose path was already checked safe.

        Raises:
            DesktopRequestError: ``git_failed`` when a worktree cannot be removed, or
                ``project_folder_unavailable`` when the filesystem refuses the removal.
        """
        deadline = asyncio.get_running_loop().time() + PROJECT_FOLDER_DELETE_BUDGET_SECONDS
        try:
            if folder.kind == "worktree":
                if os.path.lexists(folder.folder_path):
                    await self._worktree_git.worktree_remove(
                        project_home=folder.project_home, folder_path=folder.folder_path, deadline=deadline
                    )
                await self._worktree_git.worktree_prune(project_home=folder.project_home, deadline=deadline)
                return
            if os.path.lexists(folder.folder_path):
                await asyncio.to_thread(remove_tree_without_following_links, root=folder.folder_path)
        except WorktreeCheckoutRefused as error:
            raise DesktopRequestError(
                code="git_failed", message="Git could not remove the worktree."
            ) from error
        except (OSError, TimeoutError) as error:
            raise DesktopRequestError(
                code="project_folder_unavailable",
                message="The folder could not be removed from the disk.",
            ) from error

    async def _delete_folder_sessions(
        self, *, session_ids: list[str], sessions: list[LocalSessionSummaryDAO]
    ) -> list[str]:
        """Delete a removed folder's sessions, each with its descendants, after folder removal.

        Liveness is re-read after the folder's effects are gone, so a session that started
        during the removal keeps its history instead of dying under its new owner.

        Args:
            session_ids (list[str]): The folder's sessions from the pre-delete listing.
            sessions (list[LocalSessionSummaryDAO]): The same listing, reused for lineage.

        Returns:
            list[str]: The deleted session ids, descendants included.
        """
        deleted: list[str] = []
        claimed: set[str] = set()
        live_sessions: list[LocalSessionSummaryDAO] = await self._list_sessions()
        for session_id in session_ids:
            if session_id in claimed:
                continue
            descendants: list[str] = SessionDeleter.descendants_of(
                sessions=sessions, session_ids={session_id}
            )
            try:
                deleted.extend(
                    await self._deleter().delete_sessions(
                        root_id=session_id, descendants=descendants, sessions=live_sessions
                    )
                )
            except DesktopRequestError as error:
                log_warning(
                    msg="project_folder_session_delete_skipped",
                    session_id=session_id,
                    code=error.error.code,
                )
            claimed.add(session_id)
            claimed.update(descendants)
        return deleted

    def _deleter(self) -> SessionDeleter:
        """Return the session deleter this service deletes sessions through.

        Returns:
            SessionDeleter: The injected deleter.

        Raises:
            DesktopRequestError: ``project_folder_unavailable`` when the helper was composed
                without one; deletion is never served without the live-session authority.
        """
        if self._session_deleter is None:
            raise DesktopRequestError(
                code="project_folder_unavailable",
                message="Project folder deletion is unavailable on this node.",
            )
        return self._session_deleter

    async def _list_sessions(self) -> list[LocalSessionSummaryDAO]:
        """Read one session listing through the deleter's live-session authority.

        Returns:
            list[LocalSessionSummaryDAO]: Every listable local session with its state.
        """
        return await self._deleter().list_sessions()

    async def close(self) -> None:
        """Stop effects before closing their registry."""
        await self._provisioner.close()
        await self._registry.close()
