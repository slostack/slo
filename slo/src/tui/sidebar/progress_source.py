"""SidebarProgressSource — the workflow service's read seam onto the sidebar owner (118.a.2 §4).

``DetachedWorkflowAppService`` merges the sidebar rows after its workflow groups and routes a
sidebar key's progress read here. The Protocol is consumer-owned, so the service never imports the
mounted owner.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Protocol

from src.tui.workflows.dao import SessionProgressSnapshotDAO, WorkflowSessionKeyDAO, WorkflowSessionRowDAO

if TYPE_CHECKING:
    from src.tui.workflows.service import DetachedWorkflowAppService

__all__ = ["SidebarProgressSource"]


class SidebarProgressSource(Protocol):
    """What the workflow service reads from the sidebar owner."""

    def sidebar_rows(self) -> tuple[WorkflowSessionRowDAO, ...]:
        """Return the sidebar rows, oldest first, to list after the workflow groups."""
        ...

    async def load_sidebar_progress(self, *, key: WorkflowSessionKeyDAO) -> SessionProgressSnapshotDAO:
        """Return one sidebar's bounded progress."""
        ...

    def find_workflow_service(self, *, key: WorkflowSessionKeyDAO) -> Optional["DetachedWorkflowAppService"]:
        """Return the service of the sidebar that owns the workflow row ``key``, else ``None``."""
        ...

    async def refresh_sidebar_workflows(self) -> None:
        """Re-read the workflows every sidebar launched; failures never reach the caller."""
        ...
