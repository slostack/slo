"""SidebarProgressSource — the workflow service's read seam onto the sidebar owner (118.a.2 §4).

``DetachedWorkflowAppService`` merges the sidebar rows after its workflow groups and routes a
sidebar key's progress read here. The Protocol is consumer-owned, so the service never imports the
mounted owner.
"""

from __future__ import annotations

from typing import Protocol

from src.tui.workflows.dao import SessionProgressSnapshotDAO, WorkflowSessionKeyDAO, WorkflowSessionRowDAO

__all__ = ["SidebarProgressSource"]


class SidebarProgressSource(Protocol):
    """What the workflow service reads from the sidebar owner."""

    def sidebar_rows(self) -> tuple[WorkflowSessionRowDAO, ...]:
        """Return the sidebar rows, oldest first, to list after the workflow groups."""
        ...

    async def load_sidebar_progress(self, *, key: WorkflowSessionKeyDAO) -> SessionProgressSnapshotDAO:
        """Return one sidebar's bounded progress."""
        ...
