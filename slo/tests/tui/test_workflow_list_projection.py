"""Tests for the display rules of the workflow session list (spec 123).

``WorkflowListProjector`` is pure: it receives real snapshot DAOs and returns the
visible snapshot. A manual clock replaces waiting for the 30-second grace period.
"""

from __future__ import annotations

from typing import Optional

import pytest

from src.tui.components.workflow_progress.list_projection import (
    FINISHED_WORKFLOW_GRACE_SECONDS,
    MAX_LISTED_SUB_AGENTS,
    WorkflowListProjector,
)
from src.tui.workflows.dao import (
    SubAgentCountsDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
    WorkflowSessionSnapshotDAO,
)

_DISPATCH_A: str = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
_DISPATCH_B: str = "1c2d3e4f-5061-4b7c-9d0e-1f2a3b4c5d6e"
_DISPATCH_C: str = "2d3e4f50-6172-4c8d-8e1f-2a3b4c5d6e7f"


class _ManualClock:
    """Monotonic seconds that a test advances explicitly."""

    def __init__(self) -> None:
        """Start at zero seconds."""
        self.now: float = 0.0

    def __call__(self) -> float:
        """Return the current test time.

        Returns:
            float: Seconds set by the test.
        """
        return self.now

    def advance(self, *, seconds: float) -> None:
        """Move the reading forward.

        Args:
            seconds (float): Seconds to add.
        """
        self.now += seconds


def _workflow(
    *,
    orchestrator_id: str,
    orchestrator_status: str,
    sub_agent_statuses: tuple[str, ...],
    dispatch_id: str = _DISPATCH_A,
) -> tuple[WorkflowSessionRowDAO, ...]:
    """Build an orchestrator row followed by one sub-agent row per status.

    Sub-agent session ids are ``<orchestrator_id>-sub-<index>``.

    Args:
        orchestrator_id (str): Orchestrator session id.
        orchestrator_status (str): Orchestrator display status.
        sub_agent_statuses (tuple[str, ...]): Status of each sub-agent, in order.
        dispatch_id (str, optional): Attached batch scope. Defaults to ``_DISPATCH_A``.

    Returns:
        tuple[WorkflowSessionRowDAO, ...]: Rows in service order.
    """
    orchestrator: WorkflowSessionRowDAO = WorkflowSessionRowDAO(
        key=WorkflowSessionKeyDAO(
            orchestrator_session_id=orchestrator_id,
            session_id=orchestrator_id,
            attached_dispatch_id=dispatch_id,
        ),
        role="orchestrator",
        status=orchestrator_status,
        task_text="Orchestrator",
        task_text_complete=False,
    )
    sub_agents: tuple[WorkflowSessionRowDAO, ...] = tuple(
        WorkflowSessionRowDAO(
            key=WorkflowSessionKeyDAO(
                orchestrator_session_id=orchestrator_id,
                session_id=f"{orchestrator_id}-sub-{index}",
                attached_dispatch_id=dispatch_id,
            ),
            task_id=f"task-{index}",
            role="child",
            status=status,
            task_text=f"Work {index}",
            task_text_complete=False,
        )
        for index, status in enumerate(sub_agent_statuses)
    )
    return (orchestrator, *sub_agents)


def _sidebar(*, session_id: str, status: str = "running") -> WorkflowSessionRowDAO:
    """Build one sidebar discussion row.

    Args:
        session_id (str): Sidebar session id.
        status (str, optional): Sidebar display status. Defaults to ``"running"``.

    Returns:
        WorkflowSessionRowDAO: Sidebar row.
    """
    return WorkflowSessionRowDAO(
        key=WorkflowSessionKeyDAO(orchestrator_session_id="primary", session_id=session_id, source="sidebar"),
        role="sidebar",
        status=status,
        task_text="Side question",
        task_text_complete=False,
    )


def _snapshot(*rows: WorkflowSessionRowDAO, notice: Optional[str] = None) -> WorkflowSessionSnapshotDAO:
    """Wrap rows in a service snapshot.

    Args:
        *rows (WorkflowSessionRowDAO): Rows in service order.
        notice (Optional[str], optional): Snapshot notice. Defaults to None.

    Returns:
        WorkflowSessionSnapshotDAO: Snapshot.
    """
    return WorkflowSessionSnapshotDAO(rows=rows, notice=notice)


def _visible_ids(*, snapshot: WorkflowSessionSnapshotDAO) -> list[str]:
    """Return visible session ids in painted order.

    Args:
        snapshot (WorkflowSessionSnapshotDAO): Projected snapshot.

    Returns:
        list[str]: Session ids.
    """
    return [row.key.session_id for row in snapshot.rows]


def _projector_past_first_snapshot(*, clock: _ManualClock) -> WorkflowListProjector:
    """Return a projector that already observed an empty first snapshot.

    Args:
        clock (_ManualClock): Test clock.

    Returns:
        WorkflowListProjector: Projector with no history.
    """
    projector: WorkflowListProjector = WorkflowListProjector(clock=clock)
    projector.project(snapshot=_snapshot())
    return projector


@pytest.mark.parametrize(
    ("counts", "expected_text"),
    [
        (
            SubAgentCountsDAO(running=6, queued=2, done=3, failed=1),
            "6 sub-agents running · 2 queued · 3 done · 1 failed · Enter: open visualizer",
        ),
        (SubAgentCountsDAO(running=1), "1 sub-agent running · Enter: open visualizer"),
        (SubAgentCountsDAO(queued=2, done=4), "2 queued · 4 done · Enter: open visualizer"),
        (SubAgentCountsDAO(), "Enter: open visualizer"),
    ],
)
def test_summary_label_shows_only_nonzero_counts(counts: SubAgentCountsDAO, expected_text: str) -> None:
    """The label names every nonzero total and always offers the visualizer."""
    assert counts.as_text() == expected_text


class TestFinishedRows:
    """Completed rows leave; failures stay until dismissed (B1, B2, B3)."""

    def test_completed_sub_agent_leaves_while_its_orchestrator_runs(self) -> None:
        """B1: the completed sub-agent is hidden at once; its running sibling stays."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        rows = _workflow(
            orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("completed", "running")
        )

        projected: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(*rows))

        assert _visible_ids(snapshot=projected) == ["orch", "orch-sub-1"]

    def test_completed_orchestrator_stays_for_the_grace_period_then_leaves(self) -> None:
        """B2: visible at 29.9 s after completion was first observed, gone at 30 s."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        snapshot = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("completed",)
            )
        )
        clock.now = 100.0
        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == ["orch"]

        clock.now = 100.0 + FINISHED_WORKFLOW_GRACE_SECONDS - 0.1
        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == ["orch"]

        clock.now = 100.0 + FINISHED_WORKFLOW_GRACE_SECONDS
        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == []

    def test_unfinished_sub_agents_leave_with_their_completed_orchestrator(self) -> None:
        """Running sub-agents under a completed orchestrator stay for the grace period only."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        snapshot = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("running",)
            )
        )
        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == ["orch", "orch-sub-0"]

        clock.now = FINISHED_WORKFLOW_GRACE_SECONDS

        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == []

    def test_failed_and_aborted_sub_agents_stay_after_the_orchestrator_leaves(self) -> None:
        """B3: failed or aborted sub-agents stay until the service drops them on dismiss."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        snapshot = _snapshot(
            *_workflow(
                orchestrator_id="orch",
                orchestrator_status="completed",
                sub_agent_statuses=("failed", "aborted", "completed"),
            )
        )
        projector.project(snapshot=snapshot)

        clock.now = 10 * FINISHED_WORKFLOW_GRACE_SECONDS

        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == ["orch-sub-0", "orch-sub-1"]

    @pytest.mark.parametrize("orchestrator_status", ["failed", "aborted", "stalled"])
    def test_failed_aborted_or_stalled_orchestrator_stays(self, orchestrator_status: str) -> None:
        """B3: a terminal orchestrator that did not complete never expires."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        snapshot = _snapshot(
            *_workflow(orchestrator_id="orch", orchestrator_status=orchestrator_status, sub_agent_statuses=())
        )
        projector.project(snapshot=snapshot)

        clock.now = 10 * FINISHED_WORKFLOW_GRACE_SECONDS

        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == ["orch"]

    def test_completed_workflow_that_becomes_live_again_gets_a_new_grace_period(self) -> None:
        """Returning to live forgets the completion time; a later completion starts again."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        completed = _snapshot(
            *_workflow(orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=())
        )
        running = _snapshot(
            *_workflow(orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=())
        )
        projector.project(snapshot=completed)
        clock.now = 20.0
        projector.project(snapshot=running)
        clock.now = 40.0
        assert _visible_ids(snapshot=projector.project(snapshot=completed)) == ["orch"]

        clock.now = 40.0 + FINISHED_WORKFLOW_GRACE_SECONDS

        assert _visible_ids(snapshot=projector.project(snapshot=completed)) == []


class TestSubAgentLimit:
    """More than five unfinished sub-agents switch to the summary view (B4, B5, B6)."""

    def test_five_unfinished_sub_agents_keep_the_list_view(self) -> None:
        """B4: exactly the limit, pending included, keeps every row without counts."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        rows = _workflow(
            orchestrator_id="orch",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 3 + ("pending",) * (MAX_LISTED_SUB_AGENTS - 3),
        )

        projected: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(*rows))

        assert len(projected.rows) == 1 + MAX_LISTED_SUB_AGENTS
        assert all(row.sub_agent_counts is None for row in projected.rows)

    def test_sixth_unfinished_sub_agent_shows_one_summary_line(self) -> None:
        """B5: a pending sixth sub-agent switches; the line carries every total."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        rows = _workflow(
            orchestrator_id="orch",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 5 + ("pending",) + ("completed", "failed", "aborted"),
        )

        projected: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(*rows))

        assert _visible_ids(snapshot=projected) == ["orch"]
        assert projected.rows[0].sub_agent_counts == SubAgentCountsDAO(running=5, queued=1, done=1, failed=2)

    def test_orchestrators_and_sidebars_are_not_counted(self) -> None:
        """B4: two live orchestrators, five sub-agents and two sidebars stay a list."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        first = _workflow(
            orchestrator_id="orch-a", orchestrator_status="running", sub_agent_statuses=("running",) * 3
        )
        second = _workflow(
            orchestrator_id="orch-b",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 2,
            dispatch_id=_DISPATCH_B,
        )

        projected: WorkflowSessionSnapshotDAO = projector.project(
            snapshot=_snapshot(*first, _sidebar(session_id="side-1"), *second, _sidebar(session_id="side-2"))
        )

        assert len(projected.rows) == 9
        assert all(row.sub_agent_counts is None for row in projected.rows)

    def test_sub_agents_of_a_terminal_orchestrator_are_not_counted(self) -> None:
        """B4: running sub-agents under a failed orchestrator do not reach the limit."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        failed = _workflow(
            orchestrator_id="orch-a", orchestrator_status="failed", sub_agent_statuses=("running",) * 4
        )
        live = _workflow(
            orchestrator_id="orch-b",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 2,
            dispatch_id=_DISPATCH_B,
        )

        projected: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(*failed, *live))

        assert len(projected.rows) == 8
        assert all(row.sub_agent_counts is None for row in projected.rows)

    def test_counts_over_two_workflows_add_up_and_give_one_line_each(self) -> None:
        """B5: three plus three unfinished exceed the limit; each workflow keeps its own totals."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        first = _workflow(
            orchestrator_id="orch-a", orchestrator_status="running", sub_agent_statuses=("running",) * 3
        )
        second = _workflow(
            orchestrator_id="orch-b",
            orchestrator_status="running",
            sub_agent_statuses=("pending", "pending", "running", "completed"),
            dispatch_id=_DISPATCH_B,
        )

        projected: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(*first, *second))

        assert _visible_ids(snapshot=projected) == ["orch-a", "orch-b"]
        assert [row.sub_agent_counts for row in projected.rows] == [
            SubAgentCountsDAO(running=3),
            SubAgentCountsDAO(running=1, queued=2, done=1),
        ]

    def test_summary_latch_holds_while_a_workflow_is_live_and_clears_when_none_is(self) -> None:
        """B6: one unfinished sub-agent keeps the summary; no live workflow ends it."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        projector.project(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
                )
            )
        )

        one_left: WorkflowSessionSnapshotDAO = projector.project(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch",
                    orchestrator_status="running",
                    sub_agent_statuses=("completed",) * 5 + ("running",),
                )
            )
        )
        assert _visible_ids(snapshot=one_left) == ["orch"]
        assert one_left.rows[0].sub_agent_counts == SubAgentCountsDAO(running=1, done=5)

        projector.project(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch", orchestrator_status="failed", sub_agent_statuses=("failed",)
                )
            )
        )
        next_workflow: WorkflowSessionSnapshotDAO = projector.project(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch-next",
                    orchestrator_status="running",
                    sub_agent_statuses=("running",),
                    dispatch_id=_DISPATCH_B,
                )
            )
        )
        assert _visible_ids(snapshot=next_workflow) == ["orch-next", "orch-next-sub-0"]
        assert next_workflow.rows[0].sub_agent_counts is None

    def test_summary_lines_of_terminal_workflows_follow_the_finished_rules(self) -> None:
        """A completed workflow's line leaves after 30 s; a failed one stays."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        live = _workflow(
            orchestrator_id="orch-live", orchestrator_status="running", sub_agent_statuses=("running",) * 6
        )
        completed = _workflow(
            orchestrator_id="orch-done",
            orchestrator_status="completed",
            sub_agent_statuses=("completed",),
            dispatch_id=_DISPATCH_B,
        )
        failed = _workflow(
            orchestrator_id="orch-failed",
            orchestrator_status="failed",
            sub_agent_statuses=("failed",),
            dispatch_id=_DISPATCH_C,
        )
        snapshot = _snapshot(*live, *completed, *failed)
        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == [
            "orch-live",
            "orch-done",
            "orch-failed",
        ]

        clock.now = FINISHED_WORKFLOW_GRACE_SECONDS

        assert _visible_ids(snapshot=projector.project(snapshot=snapshot)) == ["orch-live", "orch-failed"]


def test_sidebar_rows_keep_their_position_in_both_views() -> None:
    """B8: the list and the summary view keep every sidebar row where the service put it."""
    projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
    small = _workflow(orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",))
    list_view: WorkflowSessionSnapshotDAO = projector.project(
        snapshot=_snapshot(_sidebar(session_id="side-1"), *small, _sidebar(session_id="side-2"))
    )
    assert _visible_ids(snapshot=list_view) == ["side-1", "orch", "orch-sub-0", "side-2"]

    busy = _workflow(
        orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
    )
    summary_view: WorkflowSessionSnapshotDAO = projector.project(
        snapshot=_snapshot(_sidebar(session_id="side-1"), *busy, _sidebar(session_id="side-2"))
    )

    assert _visible_ids(snapshot=summary_view) == ["side-1", "orch", "side-2"]
    assert summary_view.rows[0].sub_agent_counts is None
    assert summary_view.rows[2].sub_agent_counts is None


class TestObservationHistory:
    """Terminal workflows of the first snapshot are history (B9); absence forgets state."""

    def test_terminal_workflows_of_the_first_snapshot_are_hidden_until_live(self) -> None:
        """B9: history stays hidden on later refreshes and shows again once live."""
        projector: WorkflowListProjector = WorkflowListProjector(clock=_ManualClock())
        old = _workflow(
            orchestrator_id="orch-old", orchestrator_status="failed", sub_agent_statuses=("failed",)
        )
        live = _workflow(
            orchestrator_id="orch-live",
            orchestrator_status="running",
            sub_agent_statuses=("running",),
            dispatch_id=_DISPATCH_B,
        )

        first: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(*old, *live))
        second: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(*old, *live))
        assert _visible_ids(snapshot=first) == ["orch-live", "orch-live-sub-0"]
        assert _visible_ids(snapshot=second) == ["orch-live", "orch-live-sub-0"]

        revived = _workflow(
            orchestrator_id="orch-old", orchestrator_status="running", sub_agent_statuses=("running",)
        )
        assert _visible_ids(snapshot=projector.project(snapshot=_snapshot(*revived))) == [
            "orch-old",
            "orch-old-sub-0",
        ]

    def test_workflow_absent_then_back_is_treated_as_new(self) -> None:
        """A workflow missing from one snapshot loses its history and its completion time."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = WorkflowListProjector(clock=clock)
        completed = _snapshot(
            *_workflow(orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=())
        )
        assert _visible_ids(snapshot=projector.project(snapshot=completed)) == []

        projector.project(snapshot=_snapshot())
        clock.now = 500.0
        assert _visible_ids(snapshot=projector.project(snapshot=completed)) == ["orch"]

        projector.project(snapshot=_snapshot())
        clock.now = 500.0 + FINISHED_WORKFLOW_GRACE_SECONDS
        assert _visible_ids(snapshot=projector.project(snapshot=completed)) == ["orch"]

    def test_unreadable_first_snapshot_does_not_end_the_first_observation(self) -> None:
        """B9: old workflows stay hidden when they appear only after a failed first read."""
        projector: WorkflowListProjector = WorkflowListProjector(clock=_ManualClock())
        running = _workflow(
            orchestrator_id="orch-now", orchestrator_status="running", sub_agent_statuses=("running",)
        )
        old = _workflow(
            orchestrator_id="orch-old",
            orchestrator_status="failed",
            sub_agent_statuses=("failed",),
            dispatch_id=_DISPATCH_B,
        )
        projector.project(snapshot=_snapshot(*running, notice="Workflow list unavailable."))
        failed_now = _workflow(
            orchestrator_id="orch-now", orchestrator_status="failed", sub_agent_statuses=("failed",)
        )

        recovered: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(*failed_now, *old))

        assert _visible_ids(snapshot=recovered) == ["orch-now", "orch-now-sub-0"]

    @pytest.mark.parametrize("orchestrator_status", ["completed", "failed", "stalled"])
    def test_ended_workflow_of_a_late_stored_sidebar_is_history(self, orchestrator_status: str) -> None:
        """B8, B9: a stored sidebar listed after the first snapshot shows, its old workflow does not."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        stored: WorkflowSessionRowDAO = _sidebar(session_id="side", status="completed")
        old = _workflow(
            orchestrator_id="orch-old",
            orchestrator_status=orchestrator_status,
            sub_agent_statuses=("failed",),
        )

        projector.project(snapshot=_snapshot(stored))
        listed: WorkflowSessionSnapshotDAO = projector.project(snapshot=_snapshot(stored, *old))

        assert _visible_ids(snapshot=listed) == ["side"]

    def test_workflow_that_fails_below_a_sidebar_is_shown(self) -> None:
        """B3, B8: failures seen here stay listed, whether the sidebar was live or stored."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        running = _workflow(
            orchestrator_id="orch-stored", orchestrator_status="running", sub_agent_statuses=()
        )
        projector.project(
            snapshot=_snapshot(
                _sidebar(session_id="live"), _sidebar(session_id="stored", status="completed"), *running
            )
        )
        failed = _workflow(orchestrator_id="orch-live", orchestrator_status="failed", sub_agent_statuses=())
        failed_later = _workflow(
            orchestrator_id="orch-stored", orchestrator_status="failed", sub_agent_statuses=()
        )

        listed: WorkflowSessionSnapshotDAO = projector.project(
            snapshot=_snapshot(
                _sidebar(session_id="live", status="completed"),
                *failed,
                _sidebar(session_id="stored", status="completed"),
                *failed_later,
            )
        )

        assert _visible_ids(snapshot=listed) == ["live", "orch-live", "stored", "orch-stored"]

    def test_reset_forgets_history_completion_times_and_the_latch(self) -> None:
        """reset() makes the next snapshot the first one again and ends the summary view."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        busy = _workflow(
            orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
        )
        projector.project(snapshot=_snapshot(*busy))

        projector.reset()

        small = _workflow(
            orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",)
        )
        old = _workflow(
            orchestrator_id="orch-old",
            orchestrator_status="completed",
            sub_agent_statuses=(),
            dispatch_id=_DISPATCH_B,
        )
        assert _visible_ids(snapshot=projector.project(snapshot=_snapshot(*small, *old))) == [
            "orch",
            "orch-sub-0",
        ]


def test_input_snapshot_is_never_changed_and_the_notice_is_kept() -> None:
    """The projector returns a new snapshot; the service snapshot keeps every row unchanged."""
    projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
    rows = _workflow(
        orchestrator_id="orch",
        orchestrator_status="running",
        sub_agent_statuses=("running",) * 6 + ("completed",),
    )
    snapshot: WorkflowSessionSnapshotDAO = _snapshot(*rows, notice="Workflow list may be stale.")
    original: WorkflowSessionSnapshotDAO = snapshot.model_copy(deep=True)

    projected: WorkflowSessionSnapshotDAO = projector.project(snapshot=snapshot)

    assert snapshot == original
    assert all(row.sub_agent_counts is None for row in snapshot.rows)
    assert projected.notice == "Workflow list may be stale."
    assert _visible_ids(snapshot=projected) == ["orch"]
