"""Display rules of the "Ongoing workflow tasks" list (spec 123).

``WorkflowListProjector`` turns the service's full session snapshot into the
smaller snapshot the panel paints: finished rows leave, and more than
``MAX_LISTED_SUB_AGENTS`` unfinished sub-agents collapse to one line per
workflow. Hiding is display only: membership, abort and open progress views
keep using the full snapshot.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from src.tui.workflows.dao import WorkflowSessionSnapshotDAO

__all__ = ["FINISHED_WORKFLOW_GRACE_SECONDS", "MAX_LISTED_SUB_AGENTS", "WorkflowListProjector"]

FINISHED_WORKFLOW_GRACE_SECONDS: float = 30.0
"""How long a completed orchestrator row stays after completion was first observed."""

MAX_LISTED_SUB_AGENTS: int = 5
"""Most unfinished sub-agents, over all live workflows, shown as individual rows."""


class WorkflowListProjector:
    """Own which workflow rows the list shows, for one observation lifetime.

    Rows are grouped by ``(orchestrator_session_id, attached_dispatch_id)``;
    sidebar rows are kept apart and always shown in place. The projector performs
    no I/O and runs no timer: each existing refresh calls ``project``, which also
    expires finished rows. State about a workflow absent from a snapshot is forgotten.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Create a projector that has not observed any snapshot.

        Args:
            clock (Callable[[], float], optional): Monotonic seconds used to age
                completed workflows. Defaults to ``time.monotonic``.
        """
        self._clock: Callable[[], float] = clock

    def project(self, *, snapshot: WorkflowSessionSnapshotDAO) -> WorkflowSessionSnapshotDAO:
        """Return the rows to paint for one full service snapshot.

        WHO: ``WorkflowProgressComponent`` just before the panel applies rows.
        WHEN: On every refresh. The first call after construction or ``reset``
            treats already terminal workflows as history.

        Args:
            snapshot (WorkflowSessionSnapshotDAO): Full snapshot; never modified.

        Returns:
            WorkflowSessionSnapshotDAO: Visible rows in their original order with
                the same notice. Currently the snapshot itself, unchanged.
        """
        return snapshot

    def reset(self) -> None:
        """Forget all observations so the next snapshot is treated as the first.

        WHO: ``WorkflowProgressComponent`` when it clears its session rows.
        """
