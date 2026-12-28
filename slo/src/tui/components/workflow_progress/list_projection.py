"""Display rules of the "Ongoing workflow tasks" list (spec 123).

``WorkflowListProjector`` turns the service's full session snapshot into the
smaller snapshot the panel paints: finished rows leave, and more than
``MAX_LISTED_SUB_AGENTS`` unfinished sub-agents collapse to one line per
workflow, whose sub-agent rows the user can show again. A workflow seen running
stays listed until its last sub-agent has finished, even if its orchestrator
completed first. Failed or aborted sub-agents stay until dismissed: in the list view as
their own rows, in the summary view counted on their workflow's line. Hiding is
display only: membership, abort and open progress views keep using the full snapshot.

``WorkflowListRules`` is what the list component needs from such rules. The visualizer
(spec 124) shows one workflow and uses ``AllAgentsProjector``, which hides nothing.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from typing import Literal, Optional, Protocol, TypeAlias

from pydantic import BaseModel, ConfigDict

from src.tui.workflows.dao import (
    ENDED_ORCHESTRATOR_STATUSES,
    SubAgentCountsDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
    WorkflowSessionSnapshotDAO,
)

__all__ = [
    "FINISHED_SIDEBAR_GRACE_SECONDS",
    "FINISHED_SUB_AGENT_GRACE_SECONDS",
    "FINISHED_WORKFLOW_GRACE_SECONDS",
    "MAX_LISTED_SUB_AGENTS",
    "AllAgentsProjector",
    "WorkflowListProjector",
    "WorkflowListRules",
]

FINISHED_SUB_AGENT_GRACE_SECONDS: float = 5.0
"""How long a completed sub-agent row stays in the list view after completion was first observed."""

FINISHED_WORKFLOW_GRACE_SECONDS: float = 30.0
"""How long a completed orchestrator row stays after it was first observed without unfinished sub-agents.
In the summary view its line stays longer while it counts a failed or aborted sub-agent."""

FINISHED_SIDEBAR_GRACE_SECONDS: float = 30.0
"""How long the row of a sidebar that was live here stays after its end was first observed."""

MAX_LISTED_SUB_AGENTS: int = 5
"""Most unfinished sub-agents, over all live workflows, shown as individual rows."""

_UNFINISHED_SUB_AGENT_STATUSES: frozenset[str] = frozenset({"pending", "running"})
"""Sub-agent statuses counted towards ``MAX_LISTED_SUB_AGENTS``."""

_FAILED_SUB_AGENT_STATUSES: frozenset[str] = frozenset({"failed", "aborted"})
"""Sub-agent statuses kept until the user dismisses them: as rows in the list view,
counted on their workflow's summary line in the summary view."""

_LIVE_SIDEBAR_STATUSES: frozenset[str] = frozenset({"running", "ending"})
"""Statuses of a sidebar this process runs; any other sidebar was loaded from history or has ended."""

_WorkflowGroupKey: TypeAlias = tuple[str, str]
"""``(orchestrator_session_id, attached_dispatch_id)`` of one workflow's rows."""

_SUMMARY_LINE_TASK_TEXT: str = "Orchestrator"
"""Task text of a summary line built for a workflow whose orchestrator row is absent."""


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

        Rows are collected in one pass into local lists, then each group is built
        once, so grouping takes linear time however many sub-agents a workflow has.
        A group belongs to the sidebar row listed most recently before its first row.

        Args:
            rows (Iterable[WorkflowSessionRowDAO]): Full snapshot rows in service order.

        Returns:
            dict[_WorkflowGroupKey, _WorkflowGroupDAO]: One group per workflow present,
                in order of first appearance.
        """
        orchestrators: dict[_WorkflowGroupKey, WorkflowSessionRowDAO] = {}
        sub_agents: dict[_WorkflowGroupKey, list[WorkflowSessionRowDAO]] = {}
        sidebar_session_ids: dict[_WorkflowGroupKey, Optional[str]] = {}
        current_sidebar_session_id: Optional[str] = None
        for row in rows:
            if row.key.is_sidebar:
                current_sidebar_session_id = row.key.session_id
                continue
            group_key: _WorkflowGroupKey = cls.key_of(row=row)
            sidebar_session_ids.setdefault(group_key, current_sidebar_session_id)
            if row.role == "orchestrator":
                orchestrators[group_key] = row
                continue
            sub_agents.setdefault(group_key, []).append(row)
        return {
            group_key: cls(
                orchestrator=orchestrators.get(group_key),
                sub_agents=tuple(sub_agents.get(group_key, ())),
                sidebar_session_id=sidebar_session_id,
            )
            for group_key, sidebar_session_id in sidebar_session_ids.items()
        }

    @property
    def is_terminal(self) -> bool:
        """Return whether the orchestrator reached a terminal status."""
        return self.orchestrator is not None and self.orchestrator.status in ENDED_ORCHESTRATOR_STATUSES

    @property
    def is_completed(self) -> bool:
        """Return whether the orchestrator completed; its sub-agents may still be unfinished."""
        return self.orchestrator is not None and self.orchestrator.status == "completed"

    @property
    def is_finished(self) -> bool:
        """Return whether the orchestrator completed and no sub-agent is unfinished.

        This starts the workflow's grace period.
        """
        return self.is_completed and self.count_unfinished_sub_agents() == 0

    @property
    def is_live(self) -> bool:
        """Return whether work goes on in the orchestrator or, once it completed, in a sub-agent."""
        return not self.is_terminal or (self.is_completed and not self.is_finished)

    @property
    def has_failed_sub_agents(self) -> bool:
        """Return whether a failed or aborted sub-agent waits to be dismissed."""
        return any(row.status in _FAILED_SUB_AGENT_STATUSES for row in self.sub_agents)

    def is_first_sub_agent(self, *, row: WorkflowSessionRowDAO) -> bool:
        """Return whether a row is this workflow's first sub-agent in service order.

        Args:
            row (WorkflowSessionRowDAO): Sub-agent row of this workflow.

        Returns:
            bool: True for the row whose place a summary line without an
                orchestrator row takes.
        """
        return bool(self.sub_agents) and self.sub_agents[0].key == row.key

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
        return SubAgentCountsDAO.from_statuses(statuses=(row.status for row in self.sub_agents))

    def build_summary_line(self) -> Optional[WorkflowSessionRowDAO]:
        """Return the summary line of a workflow whose orchestrator row is absent.

        WHO: ``WorkflowListProjector`` in the summary view, at the place of the
            workflow's first sub-agent.
        WHEN: Only while a sub-agent is unfinished, failed or aborted. The line is
            display only and never enters the service snapshot.

        Returns:
            Optional[WorkflowSessionRowDAO]: An orchestrator row keyed by the workflow
                (running while a sub-agent is unfinished, else failed) carrying the
                sub-agent totals, or None when every sub-agent completed.
        """
        unfinished_count: int = self.count_unfinished_sub_agents()
        if not unfinished_count and not self.has_failed_sub_agents:
            return None
        first_sub_agent: WorkflowSessionRowDAO = self.sub_agents[0]
        status: Literal["running", "failed"] = "running" if unfinished_count else "failed"
        return WorkflowSessionRowDAO(
            key=WorkflowSessionKeyDAO(
                orchestrator_session_id=first_sub_agent.key.orchestrator_session_id,
                session_id=first_sub_agent.key.orchestrator_session_id,
                attached_dispatch_id=first_sub_agent.key.attached_dispatch_id,
            ),
            role="orchestrator",
            status=status,
            task_text=_SUMMARY_LINE_TASK_TEXT,
            task_text_complete=False,
            retained_batch=first_sub_agent.retained_batch,
            sub_agent_counts=self.build_sub_agent_counts(),
        )


class WorkflowListRules(Protocol):
    """Decide which rows of a full snapshot the list paints."""

    def observe_and_build_visible_snapshot(
        self, *, snapshot: WorkflowSessionSnapshotDAO
    ) -> WorkflowSessionSnapshotDAO:
        """Record what one full snapshot shows, then return the rows to paint."""
        ...

    def set_sub_agents_shown(self, *, key: WorkflowSessionKeyDAO, shown: bool) -> None:
        """Show or hide one summarized workflow's sub-agent rows from the next snapshot on."""
        ...

    def seconds_until_next_expiry(self) -> Optional[float]:
        """Return how long until a listed row must leave, or None when none will."""
        ...

    def reset(self) -> None:
        """Forget all observations so the next snapshot is treated as the first."""
        ...


class AllAgentsProjector:
    """Show every row, finished ones included; never collapse and never expire.

    Implements ``WorkflowListRules`` for the visualizer. It keeps no state.
    """

    def observe_and_build_visible_snapshot(
        self, *, snapshot: WorkflowSessionSnapshotDAO
    ) -> WorkflowSessionSnapshotDAO:
        """Return the full snapshot unchanged.

        Args:
            snapshot (WorkflowSessionSnapshotDAO): Full snapshot of this refresh.

        Returns:
            WorkflowSessionSnapshotDAO: The same object.
        """
        return snapshot

    def set_sub_agents_shown(self, *, key: WorkflowSessionKeyDAO, shown: bool) -> None:
        """Do nothing: every sub-agent row is always listed.

        Args:
            key (WorkflowSessionKeyDAO): Any row of the workflow.
            shown (bool): Ignored.
        """

    def seconds_until_next_expiry(self) -> Optional[float]:
        """Return None, because no row ever expires.

        Returns:
            Optional[float]: Always None.
        """
        return None

    def reset(self) -> None:
        """Do nothing: there are no observations to forget."""


class WorkflowListProjector:
    """Own which workflow rows the list shows, for one observation lifetime.

    Rows are grouped by ``(orchestrator_session_id, attached_dispatch_id)``;
    sidebar rows are kept apart, shown in place while live and for a grace period after
    they end; a sidebar that was never live here is not listed. The projector performs
    no I/O and runs no timer; its owner asks when the next row expires. Each refresh calls
    ``observe_and_build_visible_snapshot``, which also expires finished rows. State
    about a workflow absent from a snapshot is forgotten.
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
        # Clock reading when each sidebar seen live here was first observed ended, however it ended.
        self._sidebar_end_observed_at: dict[str, float] = {}
        # Workflows that had ended before this list started; hidden until they are live again.
        self._history: frozenset[_WorkflowGroupKey] = frozenset()
        # Clock reading when each non-history workflow was first observed finished, sub-agents included.
        self._completion_observed_at: dict[_WorkflowGroupKey, float] = {}
        # Same for each completed sub-agent; -inf when it had completed before this list started.
        self._sub_agent_completion_observed_at: dict[WorkflowSessionKeyDAO, float] = {}
        # Set once the limit is exceeded; cleared only when no workflow is live.
        self._is_summary_view: bool = False
        # Workflows whose sub-agent rows the user asked for in the summary view.
        self._expanded: frozenset[_WorkflowGroupKey] = frozenset()

    def observe_and_build_visible_snapshot(
        self, *, snapshot: WorkflowSessionSnapshotDAO
    ) -> WorkflowSessionSnapshotDAO:
        """Record what one full service snapshot shows, then return the rows to paint.

        WHO: ``WorkflowProgressComponent`` just before the panel applies rows.
        WHEN: On every refresh. Observing updates history, completion times and the
            summary latch. Until the first complete snapshot after construction or
            ``reset``, workflows that are first seen terminal are history.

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
        self._observe_snapshot(snapshot=snapshot, groups=groups, now=now)
        return self._build_visible_snapshot(snapshot=snapshot, groups=groups, now=now)

    def reset(self) -> None:
        """Forget all observations so the next snapshot is treated as the first.

        WHO: ``WorkflowProgressComponent`` when it clears its session rows.
        """
        self._has_observed_first_snapshot = False
        self._known_workflows = frozenset()
        self._sidebars_seen_live = frozenset()
        self._sidebar_end_observed_at = {}
        self._history = frozenset()
        self._completion_observed_at = {}
        self._sub_agent_completion_observed_at = {}
        self._is_summary_view = False
        self._expanded = frozenset()

    def set_sub_agents_shown(self, *, key: WorkflowSessionKeyDAO, shown: bool) -> None:
        """Show or hide one workflow's sub-agent rows in the summary view.

        WHO: ``WorkflowProgressComponent`` when the user presses Right or Left in the list.
        WHEN: Takes effect in the next built snapshot, and is forgotten when the
            workflow is gone or the summary view ends.

        Args:
            key (WorkflowSessionKeyDAO): Any row of the workflow.
            shown (bool): Whether its sub-agent rows are listed below its line.
        """
        group_key: _WorkflowGroupKey = (key.orchestrator_session_id, key.attached_dispatch_id)
        self._expanded = self._expanded | {group_key} if shown else self._expanded - {group_key}

    def seconds_until_next_expiry(self) -> Optional[float]:
        """Return how long until the next listed row's grace period ends.

        WHO: ``WorkflowProgressComponent`` after painting, to wake up exactly then
            instead of at the next refresh.

        Returns:
            Optional[float]: Seconds from now, always positive, or None when no
                grace period is running.
        """
        now: float = self._clock()
        expiry_times: tuple[float, ...] = (
            *(
                observed_at + FINISHED_SUB_AGENT_GRACE_SECONDS
                for observed_at in self._sub_agent_completion_observed_at.values()
            ),
            *(
                observed_at + FINISHED_WORKFLOW_GRACE_SECONDS
                for observed_at in self._completion_observed_at.values()
            ),
            *(
                observed_at + FINISHED_SIDEBAR_GRACE_SECONDS
                for observed_at in self._sidebar_end_observed_at.values()
            ),
        )
        return min((expiry - now for expiry in expiry_times if expiry > now), default=None)

    def _observe_snapshot(
        self,
        *,
        snapshot: WorkflowSessionSnapshotDAO,
        groups: dict[_WorkflowGroupKey, _WorkflowGroupDAO],
        now: float,
    ) -> None:
        """Update sidebars, history, completion times and the summary latch from one snapshot.

        History is decided before a snapshot without a notice ends the first
        observation, so an incomplete snapshot never turns later old workflows live.

        Args:
            snapshot (WorkflowSessionSnapshotDAO): Full snapshot of this refresh.
            groups (dict[_WorkflowGroupKey, _WorkflowGroupDAO]): Its workflows.
            now (float): Clock reading of this refresh.
        """
        self._observe_sidebars(rows=snapshot.rows, now=now)
        self._observe_workflows(groups=groups, now=now)
        # Only a fully read list ends the first observation.
        self._has_observed_first_snapshot |= snapshot.notice is None
        self._update_summary_view(groups=groups)

    def _build_visible_snapshot(
        self,
        *,
        snapshot: WorkflowSessionSnapshotDAO,
        groups: dict[_WorkflowGroupKey, _WorkflowGroupDAO],
        now: float,
    ) -> WorkflowSessionSnapshotDAO:
        """Return the rows to paint after this snapshot was observed.

        Args:
            snapshot (WorkflowSessionSnapshotDAO): Full snapshot of this refresh.
            groups (dict[_WorkflowGroupKey, _WorkflowGroupDAO]): Its workflows.
            now (float): Clock reading of this refresh.

        Returns:
            WorkflowSessionSnapshotDAO: Visible rows in service order with the same notice.
        """
        expired: frozenset[_WorkflowGroupKey] = self._find_expired_workflows(now=now)
        visible_rows: tuple[WorkflowSessionRowDAO, ...] = tuple(
            visible_row
            for row in snapshot.rows
            for visible_row in self._project_row(row=row, groups=groups, expired=expired, now=now)
            if visible_row is not None
        )
        return WorkflowSessionSnapshotDAO(rows=visible_rows, notice=snapshot.notice)

    def _observe_sidebars(self, *, rows: tuple[WorkflowSessionRowDAO, ...], now: float) -> None:
        """Remember which listed sidebars were live and when each ended; forget absent ones.

        Args:
            rows (tuple[WorkflowSessionRowDAO, ...]): Full snapshot rows.
            now (float): Clock reading of this refresh.
        """
        self._sidebars_seen_live = frozenset(
            row.key.session_id
            for row in rows
            if row.key.is_sidebar
            and (row.status in _LIVE_SIDEBAR_STATUSES or row.key.session_id in self._sidebars_seen_live)
        )
        self._sidebar_end_observed_at = {
            row.key.session_id: self._sidebar_end_observed_at.get(row.key.session_id, now)
            for row in rows
            if row.key.session_id in self._sidebars_seen_live
            and row.key.is_sidebar
            and row.status not in _LIVE_SIDEBAR_STATUSES
        }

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
        self._sub_agent_completion_observed_at = {
            row.key: self._sub_agent_completion_observed_at.get(
                row.key, -math.inf if self._predates_list(group_key=group_key, group=group) else now
            )
            for group_key, group in groups.items()
            for row in group.sub_agents
            if row.status == "completed"
        }
        self._known_workflows = frozenset(groups)
        self._completion_observed_at = {
            group_key: self._completion_observed_at.get(group_key, now)
            for group_key, group in groups.items()
            if group.is_finished and group_key not in self._history
        }

    def _predates_list(self, *, group_key: _WorkflowGroupKey, group: _WorkflowGroupDAO) -> bool:
        """Return whether what already ended in a workflow had ended before this list started.

        Stored sidebars are read separately and can arrive after the first
        snapshot, so their already ended workflows count as history whenever
        they first appear.

        Args:
            group_key (_WorkflowGroupKey): Workflow being observed.
            group (_WorkflowGroupDAO): Its rows in this snapshot.

        Returns:
            bool: True when it is first seen during the first observation or below a sidebar that was never live here.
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

        Hidden history is never live, even with a sub-agent a crash left recorded as running.

        Args:
            groups (dict[_WorkflowGroupKey, _WorkflowGroupDAO]): Workflows of this snapshot.
        """
        live_groups: list[_WorkflowGroupDAO] = [
            group for group_key, group in groups.items() if group.is_live and group_key not in self._history
        ]
        unfinished_count: int = sum(group.count_unfinished_sub_agents() for group in live_groups)
        if not live_groups:
            self._is_summary_view = False
        elif unfinished_count > MAX_LISTED_SUB_AGENTS:
            self._is_summary_view = True
        self._expanded = self._expanded & frozenset(groups) if self._is_summary_view else frozenset()

    def _find_expired_workflows(self, *, now: float) -> frozenset[_WorkflowGroupKey]:
        """Return finished workflows whose grace period has ended.

        Args:
            now (float): Clock reading of this refresh.

        Returns:
            frozenset[_WorkflowGroupKey]: Finished workflows past the grace period. Their
                orchestrator row leaves, except a summary line that still counts a
                failed or aborted sub-agent.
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
        now: float,
    ) -> tuple[Optional[WorkflowSessionRowDAO], ...]:
        """Return what is painted in one row's place; None entries are hidden.

        Args:
            row (WorkflowSessionRowDAO): One full-snapshot row.
            groups (dict[_WorkflowGroupKey, _WorkflowGroupDAO]): Workflows of this snapshot.
            expired (frozenset[_WorkflowGroupKey]): Finished workflows past the grace period.
            now (float): Clock reading of this refresh.

        Returns:
            tuple[Optional[WorkflowSessionRowDAO], ...]: The row itself, preceded by its
                workflow's summary line where that line has no row of its own.
        """
        if row.key.is_sidebar:
            return (self._project_sidebar(row=row, now=now),)
        group_key: _WorkflowGroupKey = _WorkflowGroupDAO.key_of(row=row)
        if group_key in self._history:
            return ()
        group: _WorkflowGroupDAO = groups[group_key]
        is_expired: bool = group_key in expired
        if row.role == "orchestrator":
            return (self._project_orchestrator(row=row, group=group, is_expired=is_expired),)
        sub_agent: Optional[WorkflowSessionRowDAO] = self._project_sub_agent(
            row=row, is_expired=is_expired, now=now
        )
        if not self._is_summary_view:
            return (sub_agent,)
        summary_line: Optional[WorkflowSessionRowDAO] = self._project_missing_summary_line(
            row=row, group=group
        )
        return (summary_line, sub_agent if group_key in self._expanded else None)

    def _project_sidebar(self, *, row: WorkflowSessionRowDAO, now: float) -> Optional[WorkflowSessionRowDAO]:
        """Return a live sidebar's row, or an ended one's during its grace period.

        Args:
            row (WorkflowSessionRowDAO): One sidebar row.
            now (float): Clock reading of this refresh.

        Returns:
            Optional[WorkflowSessionRowDAO]: The visible row, or None once it expired or when
                the sidebar was never live here.
        """
        if row.status in _LIVE_SIDEBAR_STATUSES:
            return row
        ended_at: Optional[float] = self._sidebar_end_observed_at.get(row.key.session_id)
        return row if ended_at is not None and now - ended_at < FINISHED_SIDEBAR_GRACE_SECONDS else None

    def _project_orchestrator(
        self, *, row: WorkflowSessionRowDAO, group: _WorkflowGroupDAO, is_expired: bool
    ) -> Optional[WorkflowSessionRowDAO]:
        """Return the orchestrator row, as a summary line in the summary view.

        An expired summary line stays while it counts a failed or aborted
        sub-agent, because the summary view hides that sub-agent's own row.

        Args:
            row (WorkflowSessionRowDAO): The workflow's orchestrator row.
            group (_WorkflowGroupDAO): The workflow's full rows.
            is_expired (bool): Whether its completion grace period ended.

        Returns:
            Optional[WorkflowSessionRowDAO]: The visible row, or None once expired
                with nothing left to dismiss.
        """
        if self._is_summary_view:
            return self._project_summary_line(row=row, group=group, is_expired=is_expired)
        return None if is_expired else row

    @staticmethod
    def _project_summary_line(
        *, row: WorkflowSessionRowDAO, group: _WorkflowGroupDAO, is_expired: bool
    ) -> Optional[WorkflowSessionRowDAO]:
        """Return the orchestrator row with its workflow's totals, unless it has expired cleanly.

        Args:
            row (WorkflowSessionRowDAO): The workflow's orchestrator row.
            group (_WorkflowGroupDAO): The workflow's full rows.
            is_expired (bool): Whether its completion grace period ended.

        Returns:
            Optional[WorkflowSessionRowDAO]: The summary line, or None once expired
                without a failed or aborted sub-agent.
        """
        if is_expired and not group.has_failed_sub_agents:
            return None
        return row.model_copy(update={"sub_agent_counts": group.build_sub_agent_counts()})

    @staticmethod
    def _project_missing_summary_line(
        *, row: WorkflowSessionRowDAO, group: _WorkflowGroupDAO
    ) -> Optional[WorkflowSessionRowDAO]:
        """Return the line of a workflow without an orchestrator row, at its first sub-agent.

        Args:
            row (WorkflowSessionRowDAO): One sub-agent row.
            group (_WorkflowGroupDAO): The sub-agent's workflow.

        Returns:
            Optional[WorkflowSessionRowDAO]: The workflow's summary line before its
                first sub-agent when no orchestrator row is listed, else None.
        """
        if group.orchestrator is not None or not group.is_first_sub_agent(row=row):
            return None
        return group.build_summary_line()

    def _project_sub_agent(
        self, *, row: WorkflowSessionRowDAO, is_expired: bool, now: float
    ) -> Optional[WorkflowSessionRowDAO]:
        """Return the sub-agent row as the list view or an expanded workflow shows it.

        Completed rows leave after their own grace period and failed or aborted rows stay until
        dismissed, even after their orchestrator left. A pending or running row always
        stays, because its workflow cannot expire before it finished; a row with any
        other status leaves with its expired orchestrator. The summary view lists these rows only for a
        workflow the user expanded and counts failures on the workflow's line.

        Args:
            row (WorkflowSessionRowDAO): One sub-agent row.
            is_expired (bool): Whether its workflow's completion grace period ended.
            now (float): Clock reading of this refresh.

        Returns:
            Optional[WorkflowSessionRowDAO]: The visible row, or None.
        """
        if row.status == "completed":
            completed_at: float = self._sub_agent_completion_observed_at[row.key]
            return row if now - completed_at < FINISHED_SUB_AGENT_GRACE_SECONDS else None
        if row.status in _FAILED_SUB_AGENT_STATUSES:
            return row
        return None if is_expired else row
