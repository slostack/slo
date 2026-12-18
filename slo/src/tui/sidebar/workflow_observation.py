"""SidebarWorkflowObservation — lists and controls the workflows each sidebar launched.

A workflow reports to the session that launched it, so a workflow started from a sidebar is owned
by that sidebar. ``DetachedWorkflowAppService`` lists, opens and aborts the workflows of exactly one
owner, so this class keeps one such service per sidebar and never teaches one service about many
owners. Every read of handle and history files happens inside those services, off the UI loop.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Protocol

from config.logger import log_warning
from src.agents.slo_agent.orchestrator.layout import OrchestrationLayout
from src.tui.workflows.dao import WorkflowSessionKeyDAO, WorkflowSessionRowDAO, WorkflowSessionSnapshotDAO

if TYPE_CHECKING:
    from src.agents.slo_agent.sessions.service import SloAgentSession
    from src.tui.workflows.service import DetachedWorkflowAppService

__all__ = ["SidebarWorkflowObservation", "SidebarWorkflowServiceFactory"]


class SidebarWorkflowServiceFactory(Protocol):
    """Builds the workflow service whose owner is one sidebar session."""

    def __call__(
        self, *, sidebar_session_id: str, session: Optional["SloAgentSession"] = None
    ) -> "DetachedWorkflowAppService":
        """Return a fresh service owned by ``sidebar_session_id``; the caller closes it.

        Args:
            sidebar_session_id (str): The sidebar that owns the workflows.
            session (Optional[SloAgentSession]): The live sidebar session whose sub-agents the
                service lists; ``None`` for a stored sidebar.
        """
        ...


class SidebarWorkflowObservation:
    """Keeps one workflow service per sidebar that has launched a workflow."""

    def __init__(self, *, service_factory: SidebarWorkflowServiceFactory, history_root: Path) -> None:
        """Bind the factory and the history root; nothing is read.

        Args:
            service_factory (SidebarWorkflowServiceFactory): Builds one service per sidebar.
            history_root (Path): Root of the session history, where each owner has a ``workflows`` folder.
        """
        self._service_factory: SidebarWorkflowServiceFactory = service_factory
        self._history_root: Path = history_root
        self._services: dict[str, "DetachedWorkflowAppService"] = {}
        self._rows: dict[str, tuple[WorkflowSessionRowDAO, ...]] = {}
        self._owners: dict[WorkflowSessionKeyDAO, str] = {}
        self._checked_ended: set[str] = set()
        self._closed: bool = False

    def observe_live_sidebar(self, *, session: "SloAgentSession") -> None:
        """Start observing a live sidebar; the same service keeps serving it after it ends.

        Args:
            session (SloAgentSession): The sidebar's own session; its id owns the workflows.
        """
        if self._closed or session.session_id in self._services:
            return
        self._services[session.session_id] = self._service_factory(
            sidebar_session_id=session.session_id, session=session
        )

    async def observe_ended_sidebars(self, *, sidebar_session_ids: tuple[str, ...]) -> None:
        """Observe the stored sidebars that own a ``workflows`` folder; each is checked once per mount.

        Args:
            sidebar_session_ids (tuple[str, ...]): Ended sidebars of the current parent.
        """
        unchecked: tuple[str, ...] = tuple(
            session_id for session_id in sidebar_session_ids if session_id not in self._checked_ended
        )
        if self._closed or not unchecked:
            return
        self._checked_ended.update(unchecked)
        owning: list[bool] = await asyncio.gather(
            *(asyncio.to_thread(self._has_workflows, sidebar_session_id=item) for item in unchecked)
        )
        await asyncio.gather(
            *(
                self._observe_stored(sidebar_session_id=session_id)
                for session_id, has_workflows in zip(unchecked, owning)
                if has_workflows
            )
        )

    async def _observe_stored(self, *, sidebar_session_id: str) -> None:
        """Observe one stored sidebar, correcting its handles once, as the main session does at mount.

        No message will ever arrive for an ended sidebar, so a workflow that died meanwhile would
        otherwise stay listed as running.
        """
        if self._closed or sidebar_session_id in self._services:
            return
        service: "DetachedWorkflowAppService" = self._service_factory(sidebar_session_id=sidebar_session_id)
        self._services[sidebar_session_id] = service
        await service.reconcile_snapshot()

    def _has_workflows(self, *, sidebar_session_id: str) -> bool:
        """Return whether the sidebar's ``workflows`` folder exists; an unreadable folder counts as absent."""
        try:
            return OrchestrationLayout.workflows_dir(
                history_root=self._history_root, owner_session_id=sidebar_session_id
            ).is_dir()
        except (OSError, ValueError):
            return False

    async def refresh(self) -> None:
        """Re-read every observed sidebar's workflows; one sidebar's failure keeps only its own old rows."""
        services: dict[str, "DetachedWorkflowAppService"] = dict(self._services)
        if self._closed or not services:
            return
        await asyncio.gather(
            *(
                self._refresh_one(sidebar_session_id=item, service=service)
                for item, service in services.items()
            )
        )

    async def _refresh_one(self, *, sidebar_session_id: str, service: "DetachedWorkflowAppService") -> None:
        """Re-read one sidebar; a failure is logged and leaves that sidebar's rows as they were."""
        try:
            snapshot: WorkflowSessionSnapshotDAO = await service.load_session_snapshot()
        except Exception:  # noqa: BLE001 - one unreadable sidebar must not hide the others
            log_warning(msg="sidebar_workflow_refresh_failed")
            return
        self._remember_rows(sidebar_session_id=sidebar_session_id, rows=snapshot.rows)

    def _remember_rows(self, *, sidebar_session_id: str, rows: tuple[WorkflowSessionRowDAO, ...]) -> None:
        """Replace one sidebar's rows and the ownership index that routes opens and aborts."""
        if self._closed:
            return
        self._owners = {key: owner for key, owner in self._owners.items() if owner != sidebar_session_id}
        self._rows[sidebar_session_id] = rows
        for row in rows:
            self._owners.setdefault(row.key, sidebar_session_id)

    def rows_for(self, *, sidebar_session_id: str) -> tuple[WorkflowSessionRowDAO, ...]:
        """Return the last read workflow rows of one sidebar; empty when none or after close."""
        return () if self._closed else self._rows.get(sidebar_session_id, ())

    def find_service(self, *, key: WorkflowSessionKeyDAO) -> Optional["DetachedWorkflowAppService"]:
        """Return the sidebar's service that lists ``key``, else ``None``."""
        owner: Optional[str] = None if self._closed else self._owners.get(key)
        return None if owner is None else self._services.get(owner)

    async def reconcile(self, *, sidebar_session_id: str) -> None:
        """Bring one sidebar's workflow state up to date after a lifecycle message.

        Only the handle states are corrected here, because a report's turn waits for this call. The
        caller asks for a list refresh, which re-reads the rows.

        Args:
            sidebar_session_id (str): Sidebar whose workflow changed state.
        """
        service: Optional["DetachedWorkflowAppService"] = self._services.get(sidebar_session_id)
        if service is None or self._closed:
            return
        try:
            await service.advance_from_reconciliation()
        except Exception:  # noqa: BLE001 - an unreadable handle keeps the rows as they were
            log_warning(msg="sidebar_workflow_reconcile_failed")

    async def live_workflow_count(self, *, sidebar_session_id: str) -> int:
        """Count the sidebar's workflows whose process is still live, after a fresh reconcile.

        Args:
            sidebar_session_id (str): Sidebar that is ending.
        """
        service: Optional["DetachedWorkflowAppService"] = self._services.get(sidebar_session_id)
        if service is None or self._closed:
            return 0
        try:
            await service.advance_from_reconciliation()
        except Exception:  # noqa: BLE001 - an unreadable handle is not counted
            log_warning(msg="sidebar_workflow_count_failed")
            return 0
        return len(service.live_workflow_labels())

    async def close(self) -> None:
        """Close and join every service; later calls do nothing."""
        self._closed = True
        services: tuple["DetachedWorkflowAppService", ...] = tuple(self._services.values())
        self._services.clear()
        self._rows.clear()
        self._owners.clear()
        await asyncio.gather(*(service.close() for service in services), return_exceptions=True)
