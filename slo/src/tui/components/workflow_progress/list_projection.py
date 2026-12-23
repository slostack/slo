"""Display rules of the "Ongoing workflow tasks" list (spec 123).

``WorkflowListProjector`` turns the service's full session snapshot into the
smaller snapshot the panel paints: finished rows leave, and more than
``MAX_LISTED_SUB_AGENTS`` unfinished sub-agents collapse to one line per
workflow. Hiding is display only: membership, abort and open progress views
keep using the full snapshot.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from typing import Optional, TypeAlias

from pydantic import BaseModel, ConfigDict

from src.tui.workflows.dao import SubAgentCountsDAO, WorkflowSessionRowDAO, WorkflowSessionSnapshotDAO

__all__ = ["FINISHED_WORKFLOW_GRACE_SECONDS", "MAX_LISTED_SUB_AGENTS", "WorkflowListProjector"]

FINISHED_WORKFLOW_GRACE_SECONDS: float = 30.0
"""How long a completed orchestrator row stays after completion was first observed."""

MAX_LISTED_SUB_AGENTS: int = 5
"""Most unfinished sub-agents, over all live workflows, shown as individual rows."""

_TERMINAL_ORCHESTRATOR_STATUSES: frozenset[str] = frozenset({"completed", "failed", "aborted", "stalled"})
"""Orchestrator statuses that end a workflow; every other status is live."""

_UNFINISHED_SUB_AGENT_STATUSES: frozenset[str] = frozenset({"pending", "running"})
"""Sub-agent statuses counted towards ``MAX_LISTED_SUB_AGENTS``."""

_FAILED_SUB_AGENT_STATUSES: frozenset[str] = frozenset({"failed", "aborted"})
"""Sub-agent statuses that stay listed until the user dismisses them."""

_LIVE_SIDEBAR_STATUSES: frozenset[str] = frozenset({"running", "ending"})
"""Statuses of a sidebar this process runs; any other sidebar was loaded from history or has ended."""

_WorkflowGroupKey: TypeAlias = tuple[str, str]
"""``(orchestrator_session_id, attached_dispatch_id)`` of one workflow's rows."""


class _WorkflowGroupDAO(BaseModel):
    """The rows of one workflow in a full snapshot, with the facts the display rules need.

    Attributes:
        orchestrator (Optional[WorkflowSessionRowDAO]): The orchestrator row; None
            when the snapshot carries only sub-agent rows, which counts as live.
        sub_agents (tuple[WorkflowSessionRowDAO, ...]): Sub-agent rows in service order.
        sidebar_session_id (Optional[str]): Sidebar that launched the workflow, which is
            the sidebar row listed above it; None for the primary session's workflows.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    orchestrator: Optional[WorkflowSessionRowDAO] = None
    sub_agents: tuple[WorkflowSessionRowDAO, ...] = ()
    sidebar_session_id: Optional[str] = None

    @staticmethod
    def key_of(*, row: WorkflowSessionRowDAO) -> _WorkflowGroupKey:
        """Return the workflow group a non-sidebar row belongs to.

        Args:
            row (WorkflowSessionRowDAO): Orchestrator or sub-agent row.

        Returns:
            _WorkflowGroupKey: ``(orchestrator_session_id, attached_dispatch_id)``.
        """
        return (row.key.orchestrator_session_id, row.key.attached_dispatch_id)

    @classmethod
    def build_by_key(
        cls, *, rows: Iterable[WorkflowSessionRowDAO]
    ) -> dict[_WorkflowGroupKey, _WorkflowGroupDAO]:
        """Group workflow rows by orchestrator and attached batch; sidebar rows belong to none.

        Args:
            rows (Iterable[WorkflowSessionRowDAO]): Full snapshot rows in service order.

        Returns:
            dict[_WorkflowGroupKey, _WorkflowGroupDAO]: One group per workflow present.
        """
        groups: dict[_WorkflowGroupKey, _WorkflowGroupDAO] = {}
        sidebar_session_id: Optional[str] = None
        for row in rows:
            if row.key.is_sidebar:
                sidebar_session_id = row.key.session_id
                continue
            group_key: _WorkflowGroupKey = cls.key_of(row=row)
            group: _WorkflowGroupDAO = groups.get(group_key, cls(sidebar_session_id=sidebar_session_id))
            groups[group_key] = group.with_row(row=row)
        return groups

    def with_row(self, *, row: WorkflowSessionRowDAO) -> _WorkflowGroupDAO:
        """Return this group extended by one more row of the same workflow.

        Args:
            row (WorkflowSessionRowDAO): Orchestrator or sub-agent row.

        Returns:
            _WorkflowGroupDAO: The extended group.
        """
        if row.role == "orchestrator":
            return self.model_copy(update={"orchestrator": row})
        return self.model_copy(update={"sub_agents": (*self.sub_agents, row)})

    @property
    def is_terminal(self) -> bool:
        """Return whether the orchestrator reached a terminal status."""
        return self.orchestrator is not None and self.orchestrator.status in _TERMINAL_ORCHESTRATOR_STATUSES

    @property
    def is_completed(self) -> bool:
        """Return whether the orchestrator completed, which starts the grace period."""
        return self.orchestrator is not None and self.orchestrator.status == "completed"

    def count_unfinished_sub_agents(self) -> int:
        """Return how many sub-agents are pending or running.

        Returns:
            int: Unfinished sub-agent count, whatever the orchestrator status.
        """
        return sum(1 for row in self.sub_agents if row.status in _UNFINISHED_SUB_AGENT_STATUSES)

    def build_sub_agent_counts(self) -> SubAgentCountsDAO:
        """Return the totals painted on this workflow's summary line.

        Returns:
            SubAgentCountsDAO: Totals over every sub-agent, hidden rows included.
        """
        statuses: list[str] = [row.status for row in self.sub_agents]
        return SubAgentCountsDAO(
            running=statuses.count("running"),
            queued=statuses.count("pending"),
            done=statuses.count("completed"),
            failed=sum(1 for status in statuses if status in _FAILED_SUB_AGENT_STATUSES),
        )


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
        # True once one complete list was observed; a snapshot with a notice is incomplete.
        self._has_observed_first_snapshot: bool = False
        # Workflows present in the previous snapshot.
        self._known_workflows: frozenset[_WorkflowGroupKey] = frozenset()
        # Sidebars seen live here; the workflows of any other sidebar predate this list.
        self._sidebars_seen_live: frozenset[str] = frozenset()
        # Workflows that had ended before this list started; hidden until they are live again.
        self._history: frozenset[_WorkflowGroupKey] = frozenset()
        # Clock reading when each non-history workflow was first observed completed.
        self._completion_observed_at: dict[_WorkflowGroupKey, float] = {}
        # Set once the limit is exceeded; cleared only when no workflow is live.
        self._is_summary_view: bool = False

    def project(self, *, snapshot: WorkflowSessionSnapshotDAO) -> WorkflowSessionSnapshotDAO:
        """Return the rows to paint for one full service snapshot.

        WHO: ``WorkflowProgressComponent`` just before the panel applies rows.
        WHEN: On every refresh. Until the first complete snapshot after construction
            or ``reset``, workflows that are first seen terminal are history.

        Args:
            snapshot (WorkflowSessionSnapshotDAO): Full snapshot; never modified.

        Returns:
            WorkflowSessionSnapshotDAO: Visible rows in their original order with
                the same notice; summary-view orchestrator rows carry sub-agent counts.
        """
        now: float = self._clock()
        groups: dict[_WorkflowGroupKey, _WorkflowGroupDAO] = _WorkflowGroupDAO.build_by_key(
            rows=snapshot.rows
        )
        self._observe_live_sidebars(rows=snapshot.rows)
        self._observe_workflows(groups=groups, now=now)
        # Only a fully read list ends the first observation.
        self._has_observed_first_snapshot |= snapshot.notice is None
        self._update_summary_view(groups=groups)
        expired: frozenset[_WorkflowGroupKey] = self._find_expired_workflows(now=now)
        projected_rows: tuple[Optional[WorkflowSessionRowDAO], ...] = tuple(
            self._project_row(row=row, groups=groups, expired=expired) for row in snapshot.rows
        )
        visible_rows: tuple[WorkflowSessionRowDAO, ...] = tuple(
            row for row in projected_rows if row is not None
        )
        return WorkflowSessionSnapshotDAO(rows=visible_rows, notice=snapshot.notice)

    def reset(self) -> None:
        """Forget all observations so the next snapshot is treated as the first.

        WHO: ``WorkflowProgressComponent`` when it clears its session rows.
        """
        self._has_observed_first_snapshot = False
        self._known_workflows = frozenset()
        self._sidebars_seen_live = frozenset()
        self._history = frozenset()
        self._completion_observed_at = {}
        self._is_summary_view = False

    def _observe_live_sidebars(self, *, rows: tuple[WorkflowSessionRowDAO, ...]) -> None:
        """Remember which listed sidebars were live at some point; forget absent ones.

        Args:
            rows (tuple[WorkflowSessionRowDAO, ...]): Full snapshot rows.
        """
        self._sidebars_seen_live = frozenset(
            row.key.session_id
            for row in rows
            if row.key.is_sidebar
            and (row.status in _LIVE_SIDEBAR_STATUSES or row.key.session_id in self._sidebars_seen_live)
        )

    def _observe_workflows(self, *, groups: dict[_WorkflowGroupKey, _WorkflowGroupDAO], now: float) -> None:
        """Record history and completion times; forget workflows that are absent or live again.

        Args:
            groups (dict[_WorkflowGroupKey, _WorkflowGroupDAO]): Workflows of this snapshot.
            now (float): Clock reading of this refresh.
        """
        self._history = frozenset(
            group_key
            for group_key, group in groups.items()
            if group.is_terminal
            and (group_key in self._history or self._predates_list(group_key=group_key, group=group))
        )
        self._known_workflows = frozenset(groups)
        self._completion_observed_at = {
            group_key: self._completion_observed_at.get(group_key, now)
            for group_key, group in groups.items()
            if group.is_completed and group_key not in self._history
        }

    def _predates_list(self, *, group_key: _WorkflowGroupKey, group: _WorkflowGroupDAO) -> bool:
        """Return whether a terminal workflow had ended before this list started.

        Stored sidebars are read separately and can arrive after the first
        snapshot, so their already ended workflows count as history whenever
        they first appear.

        Args:
            group_key (_WorkflowGroupKey): Workflow being observed.
            group (_WorkflowGroupDAO): Its rows in this snapshot.

        Returns:
            bool: True when it is first seen terminal during the first observation or
                below a sidebar that was never live here.
        """
        if group_key in self._known_workflows:
            return False
        if not self._has_observed_first_snapshot:
            return True
        return (
            group.sidebar_session_id is not None and group.sidebar_session_id not in self._sidebars_seen_live
        )

    def _update_summary_view(self, *, groups: dict[_WorkflowGroupKey, _WorkflowGroupDAO]) -> None:
        """Latch the summary view past the limit and end it when no workflow is live.

        Args:
            groups (dict[_WorkflowGroupKey, _WorkflowGroupDAO]): Workflows of this snapshot.
        """
        live_groups: list[_WorkflowGroupDAO] = [group for group in groups.values() if not group.is_terminal]
        unfinished_count: int = sum(group.count_unfinished_sub_agents() for group in live_groups)
        if not live_groups:
            self._is_summary_view = False
        elif unfinished_count > MAX_LISTED_SUB_AGENTS:
            self._is_summary_view = True

    def _find_expired_workflows(self, *, now: float) -> frozenset[_WorkflowGroupKey]:
        """Return completed workflows whose grace period has ended.

        Args:
            now (float): Clock reading of this refresh.

        Returns:
            frozenset[_WorkflowGroupKey]: Workflows whose orchestrator row leaves.
        """
        return frozenset(
            group_key
            for group_key, observed_at in self._completion_observed_at.items()
            if now - observed_at >= FINISHED_WORKFLOW_GRACE_SECONDS
        )

    def _project_row(
        self,
        *,
        row: WorkflowSessionRowDAO,
        groups: dict[_WorkflowGroupKey, _WorkflowGroupDAO],
        expired: frozenset[_WorkflowGroupKey],
    ) -> Optional[WorkflowSessionRowDAO]:
        """Return one row as painted, or None when it is hidden.

        Args:
            row (WorkflowSessionRowDAO): One full-snapshot row.
            groups (dict[_WorkflowGroupKey, _WorkflowGroupDAO]): Workflows of this snapshot.
            expired (frozenset[_WorkflowGroupKey]): Completed workflows past the grace period.

        Returns:
            Optional[WorkflowSessionRowDAO]: The visible row, or None.
        """
        if row.key.is_sidebar:
            return row
        group_key: _WorkflowGroupKey = _WorkflowGroupDAO.key_of(row=row)
        if group_key in self._history:
            return None
        is_expired: bool = group_key in expired
        if row.role == "orchestrator":
            return self._project_orchestrator(row=row, group=groups[group_key], is_expired=is_expired)
        return self._project_sub_agent(row=row, is_expired=is_expired)

    def _project_orchestrator(
        self, *, row: WorkflowSessionRowDAO, group: _WorkflowGroupDAO, is_expired: bool
    ) -> Optional[WorkflowSessionRowDAO]:
        """Return the orchestrator row, as a summary line in the summary view.

        Args:
            row (WorkflowSessionRowDAO): The workflow's orchestrator row.
            group (_WorkflowGroupDAO): The workflow's full rows.
            is_expired (bool): Whether its completion grace period ended.

        Returns:
            Optional[WorkflowSessionRowDAO]: The visible row, or None once expired.
        """
        if is_expired:
            return None
        if self._is_summary_view:
            return row.model_copy(update={"sub_agent_counts": group.build_sub_agent_counts()})
        return row

    def _project_sub_agent(
        self, *, row: WorkflowSessionRowDAO, is_expired: bool
    ) -> Optional[WorkflowSessionRowDAO]:
        """Return the sub-agent row while the list view shows it.

        Completed rows leave at once and failed or aborted rows stay until
        dismissed; any other row leaves with its expired orchestrator.

        Args:
            row (WorkflowSessionRowDAO): One sub-agent row.
            is_expired (bool): Whether its workflow's completion grace period ended.

        Returns:
            Optional[WorkflowSessionRowDAO]: The visible row, or None.
        """
        if self._is_summary_view or row.status == "completed":
            return None
        if row.status in _FAILED_SUB_AGENT_STATUSES:
            return row
        return None if is_expired else row
