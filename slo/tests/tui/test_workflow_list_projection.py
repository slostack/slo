"""Tests for the display rules of the workflow session list (spec 123).

``WorkflowListProjector`` is pure: it receives real snapshot DAOs and returns the
visible snapshot. A manual clock replaces waiting for the grace periods.
"""

from __future__ import annotations

from typing import Optional

import pytest

from src.tui.components.workflow_progress.list_projection import (
    FINISHED_SIDEBAR_GRACE_SECONDS,
    FINISHED_SUB_AGENT_GRACE_SECONDS,
    FINISHED_WORKFLOW_GRACE_SECONDS,
    MAX_LISTED_SUB_AGENTS,
    AllAgentsProjector,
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
    projector.observe_and_build_visible_snapshot(snapshot=_snapshot())
    return projector


@pytest.mark.parametrize(
    argnames=("counts", "expected_text"),
    argvalues=[
        (
            SubAgentCountsDAO(running=6, queued=2, done=3, failed=1),
            "6 sub-agents running · 2 queued · 3 done · 1 failed",
        ),
        (SubAgentCountsDAO(running=1), "1 sub-agent running"),
        (SubAgentCountsDAO(queued=2, done=4), "2 queued · 4 done"),
        (SubAgentCountsDAO(), "no sub-agents"),
    ],
)
def test_summary_label_shows_only_nonzero_counts(counts: SubAgentCountsDAO, expected_text: str) -> None:
    """The label names every nonzero total, or says that there are no sub-agents."""
    assert counts.as_text() == expected_text


@pytest.mark.parametrize(
    argnames=("counts", "expected_text"),
    argvalues=[
        (
            SubAgentCountsDAO(running=2, queued=1, done=1, failed=1),
            "2 running · 1 queued · 1 done · 1 failed",
        ),
        (SubAgentCountsDAO(running=1), "1 running"),
        (SubAgentCountsDAO(), ""),
    ],
)
def test_counts_use_the_given_running_label_and_empty_text(
    counts: SubAgentCountsDAO, expected_text: str
) -> None:
    """The visualizer's header counts agents without a noun and shows nothing for no agents."""
    assert counts.as_text(running_label="running", empty_text="") == expected_text


def test_counts_group_display_statuses() -> None:
    """Failed and aborted count together; a status without a total is not counted."""
    statuses: tuple[str, ...] = (
        "running",
        "pending",
        "completed",
        "completed",
        "failed",
        "aborted",
        "stalled",
    )

    assert SubAgentCountsDAO.from_statuses(statuses=statuses) == SubAgentCountsDAO(
        running=1, queued=1, done=2, failed=2
    )
    assert SubAgentCountsDAO.from_statuses(statuses=()) == SubAgentCountsDAO()


def test_all_agents_projector_returns_every_snapshot_as_given_and_never_expires() -> None:
    """Finished rows and more sub-agents than the limit stay listed, whatever was asked before."""
    projector: AllAgentsProjector = AllAgentsProjector()
    snapshot: WorkflowSessionSnapshotDAO = _snapshot(
        *_workflow(
            orchestrator_id="orch-a",
            orchestrator_status="completed",
            sub_agent_statuses=("completed", "failed", "aborted")
            + ("running",) * (MAX_LISTED_SUB_AGENTS + 1),
        ),
        notice="Showing last known sessions.",
    )

    assert projector.observe_and_build_visible_snapshot(snapshot=snapshot) is snapshot
    assert projector.seconds_until_next_expiry() is None

    projector.set_sub_agents_shown(key=snapshot.rows[0].key, shown=False)
    projector.reset()

    assert projector.observe_and_build_visible_snapshot(snapshot=snapshot) is snapshot
    assert projector.seconds_until_next_expiry() is None


class TestFinishedRows:
    """Completed rows leave; failures stay until dismissed, as rows in the list view (B1, B2, B3)."""

    def test_completed_sub_agent_leaves_after_five_seconds_while_its_orchestrator_runs(self) -> None:
        """B1: visible until 5 s after completion was first observed; its running sibling stays."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch",
                orchestrator_status="running",
                sub_agent_statuses=("completed", "running"),
            )
        )
        all_ids: list[str] = ["orch", "orch-sub-0", "orch-sub-1"]
        assert (
            _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == all_ids
        )

        clock.advance(seconds=FINISHED_SUB_AGENT_GRACE_SECONDS - 0.5)
        assert (
            _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == all_ids
        )

        clock.advance(seconds=0.5)
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == [
            "orch",
            "orch-sub-1",
        ]

    def test_sub_agent_completed_before_the_list_started_is_never_shown(self) -> None:
        """In a resumed live workflow, sub-agents that had already completed stay hidden."""
        projector: WorkflowListProjector = WorkflowListProjector(clock=_ManualClock())
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch",
                orchestrator_status="running",
                sub_agent_statuses=("completed", "running"),
            )
        )

        for _ in range(2):
            visible_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
                snapshot=snapshot
            )
            assert _visible_ids(snapshot=visible_snapshot) == ["orch", "orch-sub-1"]

    def test_next_expiry_is_the_earliest_remaining_grace_period(self) -> None:
        """The projector reports when a listed row leaves next, and None when nothing will."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        assert projector.seconds_until_next_expiry() is None
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("completed",)
            )
        )
        projector.observe_and_build_visible_snapshot(snapshot=snapshot)
        assert projector.seconds_until_next_expiry() == FINISHED_SUB_AGENT_GRACE_SECONDS

        clock.advance(seconds=FINISHED_SUB_AGENT_GRACE_SECONDS)
        assert (
            projector.seconds_until_next_expiry()
            == FINISHED_WORKFLOW_GRACE_SECONDS - FINISHED_SUB_AGENT_GRACE_SECONDS
        )

        clock.advance(seconds=FINISHED_WORKFLOW_GRACE_SECONDS)
        assert projector.seconds_until_next_expiry() is None

    def test_completed_orchestrator_stays_for_the_grace_period_then_leaves(self) -> None:
        """B2: visible at 29.9 s after completion was first observed, gone at 30 s."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("completed",)
            )
        )
        clock.now = 100.0
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == [
            "orch",
            "orch-sub-0",
        ]

        clock.now = 100.0 + FINISHED_WORKFLOW_GRACE_SECONDS - 0.1
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == [
            "orch"
        ]

        clock.now = 100.0 + FINISHED_WORKFLOW_GRACE_SECONDS
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == []

    @pytest.mark.parametrize(argnames="unfinished_status", argvalues=["pending", "running"])
    def test_completed_orchestrator_stays_until_its_last_sub_agent_finished(
        self, unfinished_status: str
    ) -> None:
        """The 30-second grace period starts when the last sub-agent finishes, not before."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",)
                )
            )
        )
        still_working: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch",
                orchestrator_status="completed",
                sub_agent_statuses=(unfinished_status,),
            )
        )
        projector.observe_and_build_visible_snapshot(snapshot=still_working)
        assert projector.seconds_until_next_expiry() is None

        clock.now = 10 * FINISHED_WORKFLOW_GRACE_SECONDS
        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=still_working)
        ) == ["orch", "orch-sub-0"]

        all_finished: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("completed",)
            )
        )
        projector.observe_and_build_visible_snapshot(snapshot=all_finished)
        clock.advance(seconds=FINISHED_SUB_AGENT_GRACE_SECONDS)
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=all_finished)) == [
            "orch"
        ]
        clock.advance(seconds=FINISHED_WORKFLOW_GRACE_SECONDS - FINISHED_SUB_AGENT_GRACE_SECONDS - 0.1)
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=all_finished)) == [
            "orch"
        ]
        clock.advance(seconds=0.1)
        assert (
            _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=all_finished)) == []
        )

    def test_sub_agent_that_runs_again_restarts_the_grace_period(self) -> None:
        """A completed workflow whose sub-agent runs again waits for that sub-agent."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        finished: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("completed",)
            )
        )
        working_again: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("running",)
            )
        )
        projector.observe_and_build_visible_snapshot(snapshot=finished)
        clock.advance(seconds=FINISHED_WORKFLOW_GRACE_SECONDS - 1)
        projector.observe_and_build_visible_snapshot(snapshot=working_again)
        clock.advance(seconds=FINISHED_WORKFLOW_GRACE_SECONDS)
        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=working_again)
        ) == ["orch", "orch-sub-0"]

        projector.observe_and_build_visible_snapshot(snapshot=finished)

        assert projector.seconds_until_next_expiry() == FINISHED_SUB_AGENT_GRACE_SECONDS
        clock.advance(seconds=FINISHED_WORKFLOW_GRACE_SECONDS - 1)
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=finished)) == [
            "orch"
        ]

    def test_ended_workflow_of_the_first_snapshot_stays_hidden_with_a_running_sub_agent(self) -> None:
        """A sub-agent left recorded as running by a crash does not bring its old workflow back."""
        projector: WorkflowListProjector = WorkflowListProjector(clock=_ManualClock())
        leftover: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("running",) * 6
            )
        )

        for _ in range(2):
            assert (
                _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=leftover)) == []
            )

    def test_failed_and_aborted_sub_agents_stay_after_the_orchestrator_leaves(self) -> None:
        """B3: in the list view failed or aborted sub-agent rows outlive the orchestrator until dismissed."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch",
                orchestrator_status="completed",
                sub_agent_statuses=("failed", "aborted", "completed"),
            )
        )
        projector.observe_and_build_visible_snapshot(snapshot=snapshot)

        clock.now = 10 * FINISHED_WORKFLOW_GRACE_SECONDS

        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == [
            "orch-sub-0",
            "orch-sub-1",
        ]

    @pytest.mark.parametrize(argnames="orchestrator_status", argvalues=["failed", "aborted", "stalled"])
    def test_failed_aborted_or_stalled_orchestrator_stays(self, orchestrator_status: str) -> None:
        """B3: a terminal orchestrator that did not complete never expires."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(orchestrator_id="orch", orchestrator_status=orchestrator_status, sub_agent_statuses=())
        )
        projector.observe_and_build_visible_snapshot(snapshot=snapshot)

        clock.now = 10 * FINISHED_WORKFLOW_GRACE_SECONDS

        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == [
            "orch"
        ]

    def test_completed_workflow_that_becomes_live_again_gets_a_new_grace_period(self) -> None:
        """Returning to live forgets the completion time; a later completion starts again."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        completed_snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=())
        )
        running_snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=())
        )
        projector.observe_and_build_visible_snapshot(snapshot=completed_snapshot)
        clock.now = 20.0
        projector.observe_and_build_visible_snapshot(snapshot=running_snapshot)
        clock.now = 40.0
        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=completed_snapshot)
        ) == ["orch"]

        clock.now = 40.0 + FINISHED_WORKFLOW_GRACE_SECONDS

        assert (
            _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=completed_snapshot))
            == []
        )


class TestSubAgentLimit:
    """More than five unfinished sub-agents switch to the summary view (B4, B5, B6)."""

    def test_five_unfinished_sub_agents_keep_the_list_view(self) -> None:
        """B4: exactly the limit, pending included, keeps every row without counts."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 3 + ("pending",) * (MAX_LISTED_SUB_AGENTS - 3),
        )

        projected: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*workflow_rows)
        )

        assert len(projected.rows) == 1 + MAX_LISTED_SUB_AGENTS
        assert all(row.sub_agent_counts is None for row in projected.rows)

    def test_sixth_unfinished_sub_agent_shows_one_summary_line(self) -> None:
        """B5: a pending sixth sub-agent switches; the line carries every total."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 5 + ("pending",) + ("completed", "failed", "aborted"),
        )

        projected: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*workflow_rows)
        )

        assert _visible_ids(snapshot=projected) == ["orch"]
        assert projected.rows[0].sub_agent_counts == SubAgentCountsDAO(running=5, queued=1, done=1, failed=2)

    def test_orchestrators_and_sidebars_are_not_counted(self) -> None:
        """B4: two live orchestrators, five sub-agents and two sidebars stay a list."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        first_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-a", orchestrator_status="running", sub_agent_statuses=("running",) * 3
        )
        second_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-b",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 2,
            dispatch_id=_DISPATCH_B,
        )

        projected: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                *first_workflow_rows,
                _sidebar(session_id="side-1"),
                *second_workflow_rows,
                _sidebar(session_id="side-2"),
            )
        )

        assert len(projected.rows) == 9
        assert all(row.sub_agent_counts is None for row in projected.rows)

    def test_sub_agents_of_a_terminal_orchestrator_are_not_counted(self) -> None:
        """B4: running sub-agents under a failed orchestrator do not reach the limit."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        failed_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-a", orchestrator_status="failed", sub_agent_statuses=("running",) * 4
        )
        live_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-b",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 2,
            dispatch_id=_DISPATCH_B,
        )

        projected: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*failed_workflow_rows, *live_workflow_rows)
        )

        assert len(projected.rows) == 8
        assert all(row.sub_agent_counts is None for row in projected.rows)

    def test_counts_over_two_workflows_add_up_and_give_one_line_each(self) -> None:
        """B5: three plus three unfinished exceed the limit; each workflow keeps its own totals."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        first_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-a", orchestrator_status="running", sub_agent_statuses=("running",) * 3
        )
        second_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-b",
            orchestrator_status="running",
            sub_agent_statuses=("pending", "pending", "running", "completed"),
            dispatch_id=_DISPATCH_B,
        )

        projected: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*first_workflow_rows, *second_workflow_rows)
        )

        assert _visible_ids(snapshot=projected) == ["orch-a", "orch-b"]
        assert [row.sub_agent_counts for row in projected.rows] == [
            SubAgentCountsDAO(running=3),
            SubAgentCountsDAO(running=1, queued=2, done=1),
        ]

    def test_summary_latch_holds_while_a_workflow_is_live_and_clears_when_none_is(self) -> None:
        """B6: one unfinished sub-agent keeps the summary; no live workflow ends it."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
                )
            )
        )

        one_unfinished_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch",
                    orchestrator_status="running",
                    sub_agent_statuses=("completed",) * 5 + ("running",),
                )
            )
        )
        assert _visible_ids(snapshot=one_unfinished_snapshot) == ["orch"]
        assert one_unfinished_snapshot.rows[0].sub_agent_counts == SubAgentCountsDAO(running=1, done=5)

        projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch", orchestrator_status="failed", sub_agent_statuses=("failed",)
                )
            )
        )
        next_workflow_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch-next",
                    orchestrator_status="running",
                    sub_agent_statuses=("running",),
                    dispatch_id=_DISPATCH_B,
                )
            )
        )
        assert _visible_ids(snapshot=next_workflow_snapshot) == ["orch-next", "orch-next-sub-0"]
        assert next_workflow_snapshot.rows[0].sub_agent_counts is None

    def test_summary_view_holds_while_a_completed_orchestrator_has_running_sub_agents(self) -> None:
        """An orchestrator that completes first keeps its one line; its sub-agent rows do not unfold."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
                )
            )
        )
        orchestrator_completed: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=("running",) * 6
            )
        )
        projector.observe_and_build_visible_snapshot(snapshot=orchestrator_completed)
        clock.now = 10 * FINISHED_WORKFLOW_GRACE_SECONDS

        visible_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=orchestrator_completed
        )

        assert _visible_ids(snapshot=visible_snapshot) == ["orch"]
        assert visible_snapshot.rows[0].sub_agent_counts == SubAgentCountsDAO(running=6)

    def test_leftover_sub_agents_of_a_hidden_old_workflow_are_not_counted(self) -> None:
        """Sub-agents a crash left recorded as running never switch a live workflow to the summary."""
        projector: WorkflowListProjector = WorkflowListProjector(clock=_ManualClock())
        old_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-old", orchestrator_status="completed", sub_agent_statuses=("running",) * 6
        )
        live_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-live",
            orchestrator_status="running",
            sub_agent_statuses=("running",),
            dispatch_id=_DISPATCH_B,
        )

        visible_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*old_workflow_rows, *live_workflow_rows)
        )

        assert _visible_ids(snapshot=visible_snapshot) == ["orch-live", "orch-live-sub-0"]

    def test_summary_lines_of_terminal_workflows_follow_the_finished_rules(self) -> None:
        """A completed workflow's line leaves after 30 s; a failed one stays."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        live_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-live", orchestrator_status="running", sub_agent_statuses=("running",) * 6
        )
        completed_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-done",
            orchestrator_status="completed",
            sub_agent_statuses=("completed",),
            dispatch_id=_DISPATCH_B,
        )
        failed_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-failed",
            orchestrator_status="failed",
            sub_agent_statuses=("failed",),
            dispatch_id=_DISPATCH_C,
        )
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *live_workflow_rows, *completed_workflow_rows, *failed_workflow_rows
        )
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == [
            "orch-live",
            "orch-done",
            "orch-failed",
        ]

        clock.now = FINISHED_WORKFLOW_GRACE_SECONDS

        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == [
            "orch-live",
            "orch-failed",
        ]


def test_sidebar_rows_keep_their_position_in_both_views() -> None:
    """B8: the list and the summary view keep every sidebar row where the service put it."""
    projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
    small_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
        orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",)
    )
    list_view: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
        snapshot=_snapshot(_sidebar(session_id="side-1"), *small_workflow_rows, _sidebar(session_id="side-2"))
    )
    assert _visible_ids(snapshot=list_view) == ["side-1", "orch", "orch-sub-0", "side-2"]

    busy_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
        orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
    )
    summary_view: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
        snapshot=_snapshot(_sidebar(session_id="side-1"), *busy_workflow_rows, _sidebar(session_id="side-2"))
    )

    assert _visible_ids(snapshot=summary_view) == ["side-1", "orch", "side-2"]
    assert summary_view.rows[0].sub_agent_counts is None
    assert summary_view.rows[2].sub_agent_counts is None


@pytest.mark.parametrize("ended_status", ["completed", "failed", "interrupted"])
def test_ended_sidebar_leaves_after_its_grace_period(ended_status: str) -> None:
    """An ended sidebar leaves after 30 seconds; its running workflow stays."""
    clock: _ManualClock = _ManualClock()
    projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
    workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
        orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=()
    )
    projector.observe_and_build_visible_snapshot(
        snapshot=_snapshot(_sidebar(session_id="side"), *workflow_rows)
    )
    ended: WorkflowSessionSnapshotDAO = _snapshot(
        _sidebar(session_id="side", status=ended_status), *workflow_rows
    )

    assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=ended)) == [
        "side",
        "orch",
    ]
    assert projector.seconds_until_next_expiry() == FINISHED_SIDEBAR_GRACE_SECONDS

    clock.advance(seconds=FINISHED_SIDEBAR_GRACE_SECONDS)

    assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=ended)) == ["orch"]
    assert projector.seconds_until_next_expiry() is None


class TestObservationHistory:
    """Terminal workflows of the first snapshot are history (B9); absence forgets state."""

    def test_terminal_workflows_of_the_first_snapshot_are_hidden_until_live(self) -> None:
        """B9: history stays hidden on later refreshes and shows again once live."""
        projector: WorkflowListProjector = WorkflowListProjector(clock=_ManualClock())
        old_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-old", orchestrator_status="failed", sub_agent_statuses=("failed",)
        )
        live_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-live",
            orchestrator_status="running",
            sub_agent_statuses=("running",),
            dispatch_id=_DISPATCH_B,
        )

        first_visible_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*old_workflow_rows, *live_workflow_rows)
        )
        second_visible_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*old_workflow_rows, *live_workflow_rows)
        )
        assert _visible_ids(snapshot=first_visible_snapshot) == ["orch-live", "orch-live-sub-0"]
        assert _visible_ids(snapshot=second_visible_snapshot) == ["orch-live", "orch-live-sub-0"]

        revived_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-old", orchestrator_status="running", sub_agent_statuses=("running",)
        )
        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=_snapshot(*revived_workflow_rows))
        ) == [
            "orch-old",
            "orch-old-sub-0",
        ]

    def test_workflow_absent_then_back_is_treated_as_new(self) -> None:
        """A workflow missing from one snapshot loses its history and its completion time."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = WorkflowListProjector(clock=clock)
        completed_snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(orchestrator_id="orch", orchestrator_status="completed", sub_agent_statuses=())
        )
        assert (
            _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=completed_snapshot))
            == []
        )

        projector.observe_and_build_visible_snapshot(snapshot=_snapshot())
        clock.now = 500.0
        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=completed_snapshot)
        ) == ["orch"]

        projector.observe_and_build_visible_snapshot(snapshot=_snapshot())
        clock.now = 500.0 + FINISHED_WORKFLOW_GRACE_SECONDS
        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=completed_snapshot)
        ) == ["orch"]

    def test_unreadable_first_snapshot_does_not_end_the_first_observation(self) -> None:
        """B9: old workflows stay hidden when they appear only after a failed first read."""
        projector: WorkflowListProjector = WorkflowListProjector(clock=_ManualClock())
        running_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-now", orchestrator_status="running", sub_agent_statuses=("running",)
        )
        old_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-old",
            orchestrator_status="failed",
            sub_agent_statuses=("failed",),
            dispatch_id=_DISPATCH_B,
        )
        projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*running_workflow_rows, notice="Workflow list unavailable.")
        )
        now_failed_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-now", orchestrator_status="failed", sub_agent_statuses=("failed",)
        )

        recovered_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*now_failed_workflow_rows, *old_workflow_rows)
        )

        assert _visible_ids(snapshot=recovered_snapshot) == ["orch-now", "orch-now-sub-0"]

    @pytest.mark.parametrize(argnames="orchestrator_status", argvalues=["completed", "failed", "stalled"])
    def test_ended_workflow_of_a_late_stored_sidebar_is_history(self, orchestrator_status: str) -> None:
        """B8, B9: neither a stored sidebar listed after the first snapshot nor its old workflow shows."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        stored_sidebar_row: WorkflowSessionRowDAO = _sidebar(session_id="side", status="completed")
        old_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-old",
            orchestrator_status=orchestrator_status,
            sub_agent_statuses=("failed",),
        )

        projector.observe_and_build_visible_snapshot(snapshot=_snapshot(stored_sidebar_row))
        listed_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(stored_sidebar_row, *old_workflow_rows)
        )

        assert _visible_ids(snapshot=listed_snapshot) == []

    def test_workflow_that_fails_below_a_sidebar_is_shown(self) -> None:
        """B3, B8: failures seen here stay listed, whether the sidebar was live or stored."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        running_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-stored", orchestrator_status="running", sub_agent_statuses=()
        )
        projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                _sidebar(session_id="live"),
                _sidebar(session_id="stored", status="completed"),
                *running_workflow_rows,
            )
        )
        live_sidebar_failed_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-live", orchestrator_status="failed", sub_agent_statuses=()
        )
        stored_sidebar_failed_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-stored", orchestrator_status="failed", sub_agent_statuses=()
        )

        listed_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                _sidebar(session_id="live", status="completed"),
                *live_sidebar_failed_workflow_rows,
                _sidebar(session_id="stored", status="completed"),
                *stored_sidebar_failed_workflow_rows,
            )
        )

        assert _visible_ids(snapshot=listed_snapshot) == ["live", "orch-live", "orch-stored"]

    def test_reset_forgets_history_completion_times_and_the_latch(self) -> None:
        """reset() makes the next snapshot the first one again and ends the summary view."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        busy_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
        )
        projector.observe_and_build_visible_snapshot(snapshot=_snapshot(*busy_workflow_rows))

        projector.reset()

        small_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",)
        )
        old_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-old",
            orchestrator_status="completed",
            sub_agent_statuses=(),
            dispatch_id=_DISPATCH_B,
        )
        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(
                snapshot=_snapshot(*small_workflow_rows, *old_workflow_rows)
            )
        ) == [
            "orch",
            "orch-sub-0",
        ]


def test_input_snapshot_is_never_changed_and_the_notice_is_kept() -> None:
    """The projector returns a new snapshot; the service snapshot keeps every row unchanged."""
    projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
    workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
        orchestrator_id="orch",
        orchestrator_status="running",
        sub_agent_statuses=("running",) * 6 + ("completed",),
    )
    snapshot: WorkflowSessionSnapshotDAO = _snapshot(*workflow_rows, notice="Workflow list may be stale.")
    original: WorkflowSessionSnapshotDAO = snapshot.model_copy(deep=True)

    projected: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(snapshot=snapshot)

    assert snapshot == original
    assert all(row.sub_agent_counts is None for row in snapshot.rows)
    assert projected.notice == "Workflow list may be stale."
    assert _visible_ids(snapshot=projected) == ["orch"]


class TestSummaryViewKeepsFailures:
    """The summary view never drops a failure that the list view would keep (audit D1, D2)."""

    @pytest.mark.parametrize(argnames="failed_status", argvalues=["failed", "aborted"])
    def test_expired_completed_workflow_with_a_failure_keeps_its_summary_line(
        self, failed_status: str
    ) -> None:
        """D1: past the grace period the completed workflow's line stays and counts the failure."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        completed_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-done",
            orchestrator_status="completed",
            sub_agent_statuses=(failed_status, "completed"),
        )
        busy_workflow_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch-live",
            orchestrator_status="running",
            sub_agent_statuses=("running",) * 6,
            dispatch_id=_DISPATCH_B,
        )
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(*completed_workflow_rows, *busy_workflow_rows)
        projector.observe_and_build_visible_snapshot(snapshot=snapshot)
        clock.now = FINISHED_WORKFLOW_GRACE_SECONDS

        visible_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=snapshot
        )

        assert _visible_ids(snapshot=visible_snapshot) == ["orch-done", "orch-live"]
        completed_line: WorkflowSessionRowDAO = visible_snapshot.rows[0]
        assert completed_line.sub_agent_counts == SubAgentCountsDAO(done=1, failed=1)
        assert "1 failed" in completed_line.sub_agent_counts.as_text()

    def test_sub_agents_without_an_orchestrator_row_give_one_summary_line(self) -> None:
        """D2: the line takes the first sub-agent's place, carries the workflow key and leaves when done."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        running_sub_agent_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
        )[1:]
        input_snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            _sidebar(session_id="side"), *running_sub_agent_rows
        )

        running_view: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=input_snapshot
        )

        assert _visible_ids(snapshot=running_view) == ["side", "orch"]
        summary_line: WorkflowSessionRowDAO = running_view.rows[1]
        assert summary_line.key == WorkflowSessionKeyDAO(
            orchestrator_session_id="orch", session_id="orch", attached_dispatch_id=_DISPATCH_A
        )
        assert summary_line.role == "orchestrator"
        assert summary_line.status == "running"
        assert summary_line.sub_agent_counts == SubAgentCountsDAO(running=6)
        assert all(row.role != "orchestrator" for row in input_snapshot.rows)

        failed_sub_agent_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("completed", "failed")
        )[1:]
        failed_view: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*failed_sub_agent_rows)
        )
        assert _visible_ids(snapshot=failed_view) == ["orch"]
        assert failed_view.rows[0].status == "failed"
        assert failed_view.rows[0].sub_agent_counts == SubAgentCountsDAO(done=1, failed=1)

        completed_sub_agent_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
            orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("completed",) * 6
        )[1:]
        completed_view: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(_sidebar(session_id="side"), *completed_sub_agent_rows)
        )
        assert _visible_ids(snapshot=completed_view) == ["side"]

    def test_retained_sub_agents_without_an_orchestrator_row_open_their_own_batch(self) -> None:
        """D2, D4: the line of an older batch keeps its tag and never offers the current visualizer."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        retained_sub_agent_rows: tuple[WorkflowSessionRowDAO, ...] = tuple(
            row.model_copy(update={"retained_batch": True})
            for row in _workflow(
                orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
            )[1:]
        )

        visible_snapshot: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(*retained_sub_agent_rows)
        )

        summary_line: WorkflowSessionRowDAO = visible_snapshot.rows[0]
        assert summary_line.has_visualizer is False
        assert summary_line.summary_label == "[retained batch] 6 sub-agents running"


class TestShownSubAgents:
    """``set_sub_agents_shown`` lists one summarized workflow's sub-agents below its line."""

    @staticmethod
    def _two_workflows(*, first_running: int = 6) -> WorkflowSessionSnapshotDAO:
        """Build a sidebar, a workflow with ``first_running`` sub-agents and one with two.

        Args:
            first_running (int, optional): Running sub-agents of ``orch-a``. Defaults to 6.

        Returns:
            WorkflowSessionSnapshotDAO: Snapshot in service order.
        """
        return _snapshot(
            _sidebar(session_id="side"),
            *_workflow(
                orchestrator_id="orch-a",
                orchestrator_status="running",
                sub_agent_statuses=("running",) * first_running,
            ),
            *_workflow(
                orchestrator_id="orch-b",
                orchestrator_status="running",
                sub_agent_statuses=("running", "pending"),
                dispatch_id=_DISPATCH_B,
            ),
        )

    @staticmethod
    def _key(*, orchestrator_id: str, dispatch_id: str = _DISPATCH_A) -> WorkflowSessionKeyDAO:
        """Return a workflow's orchestrator key.

        Args:
            orchestrator_id (str): Orchestrator session id.
            dispatch_id (str, optional): Attached batch scope. Defaults to ``_DISPATCH_A``.

        Returns:
            WorkflowSessionKeyDAO: Key of its summary line.
        """
        return WorkflowSessionKeyDAO(
            orchestrator_session_id=orchestrator_id,
            session_id=orchestrator_id,
            attached_dispatch_id=dispatch_id,
        )

    def test_rows_are_listed_below_their_line_in_service_order_and_hidden_again(self) -> None:
        """Only the chosen workflow unfolds, every row keeps its place, and hiding restores the summary."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        snapshot: WorkflowSessionSnapshotDAO = self._two_workflows()
        collapsed_ids: list[str] = ["side", "orch-a", "orch-b"]
        assert (
            _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot))
            == collapsed_ids
        )

        projector.set_sub_agents_shown(key=self._key(orchestrator_id="orch-a"), shown=True)
        one_shown: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=snapshot
        )
        assert _visible_ids(snapshot=one_shown) == [
            "side",
            "orch-a",
            *(f"orch-a-sub-{index}" for index in range(6)),
            "orch-b",
        ]
        assert one_shown.rows[1].sub_agent_counts == SubAgentCountsDAO(running=6)

        projector.set_sub_agents_shown(
            key=self._key(orchestrator_id="orch-b", dispatch_id=_DISPATCH_B), shown=True
        )
        both_shown: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
            snapshot=snapshot
        )
        assert [row.key for row in both_shown.rows] == [row.key for row in snapshot.rows]

        projector.set_sub_agents_shown(key=self._key(orchestrator_id="orch-a"), shown=False)
        projector.set_sub_agents_shown(
            key=self._key(orchestrator_id="orch-b", dispatch_id=_DISPATCH_B), shown=False
        )
        assert (
            _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot))
            == collapsed_ids
        )

    def test_rows_without_an_orchestrator_row_follow_their_built_summary_line(self) -> None:
        """The line built for a workflow without an orchestrator row stays above its sub-agents."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        snapshot: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch", orchestrator_status="running", sub_agent_statuses=("running",) * 6
            )[1:]
        )
        summary: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(snapshot=snapshot)

        projector.set_sub_agents_shown(key=summary.rows[0].key, shown=True)

        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=snapshot)) == [
            "orch",
            *(f"orch-sub-{index}" for index in range(6)),
        ]

    def test_completed_sub_agent_leaves_a_shown_workflow_after_five_seconds(self) -> None:
        """Shown rows follow the same finished rules as the list view."""
        clock: _ManualClock = _ManualClock()
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=clock)
        projector.observe_and_build_visible_snapshot(snapshot=self._two_workflows())
        projector.set_sub_agents_shown(key=self._key(orchestrator_id="orch-a"), shown=True)
        one_completed: WorkflowSessionSnapshotDAO = _snapshot(
            *_workflow(
                orchestrator_id="orch-a",
                orchestrator_status="running",
                sub_agent_statuses=("completed", "running", "failed"),
            )
        )
        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=one_completed)
        ) == ["orch-a", "orch-a-sub-0", "orch-a-sub-1", "orch-a-sub-2"]

        clock.advance(seconds=FINISHED_SUB_AGENT_GRACE_SECONDS)

        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=one_completed)
        ) == ["orch-a", "orch-a-sub-1", "orch-a-sub-2"]

    def test_shown_rows_are_forgotten_when_the_summary_view_ends(self) -> None:
        """A later summary view starts collapsed."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        projector.observe_and_build_visible_snapshot(snapshot=self._two_workflows())
        projector.set_sub_agents_shown(key=self._key(orchestrator_id="orch-a"), shown=True)
        projector.observe_and_build_visible_snapshot(
            snapshot=_snapshot(
                *_workflow(
                    orchestrator_id="orch-a", orchestrator_status="failed", sub_agent_statuses=("failed",)
                )
            )
        )

        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=self._two_workflows())
        ) == ["side", "orch-a", "orch-b"]

    def test_shown_rows_are_forgotten_when_the_workflow_disappears(self) -> None:
        """A workflow that comes back during the same summary view is collapsed again."""
        projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
        projector.observe_and_build_visible_snapshot(snapshot=self._two_workflows())
        projector.set_sub_agents_shown(key=self._key(orchestrator_id="orch-a"), shown=True)
        only_second: WorkflowSessionSnapshotDAO = WorkflowSessionSnapshotDAO(
            rows=tuple(
                row for row in self._two_workflows().rows if row.key.orchestrator_session_id == "orch-b"
            )
        )
        assert _visible_ids(snapshot=projector.observe_and_build_visible_snapshot(snapshot=only_second)) == [
            "orch-b"
        ]

        assert _visible_ids(
            snapshot=projector.observe_and_build_visible_snapshot(snapshot=self._two_workflows())
        ) == ["side", "orch-a", "orch-b"]


def _interleave(
    *, first: tuple[WorkflowSessionRowDAO, ...], second: tuple[WorkflowSessionRowDAO, ...]
) -> tuple[WorkflowSessionRowDAO, ...]:
    """Alternate the rows of two equally long workflows, as an unsorted service list could.

    Args:
        first (tuple[WorkflowSessionRowDAO, ...]): Rows of one workflow.
        second (tuple[WorkflowSessionRowDAO, ...]): Rows of another workflow, same length.

    Returns:
        tuple[WorkflowSessionRowDAO, ...]: ``first[0], second[0], first[1], second[1], ...``.
    """
    return tuple(row for pair in zip(first, second, strict=True) for row in pair)


def test_many_interleaved_rows_keep_their_order_and_grouping() -> None:
    """D3: grouping in one pass keeps every row in place and each workflow's own totals."""
    projector: WorkflowListProjector = _projector_past_first_snapshot(clock=_ManualClock())
    first_statuses: tuple[str, ...] = ("failed",) * 200 + ("running",) * 2
    second_statuses: tuple[str, ...] = ("aborted",) * 200 + ("running",) * 2
    first_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
        orchestrator_id="orch-a", orchestrator_status="running", sub_agent_statuses=first_statuses
    )
    second_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
        orchestrator_id="orch-b",
        orchestrator_status="running",
        sub_agent_statuses=second_statuses,
        dispatch_id=_DISPATCH_B,
    )
    interleaved_rows: tuple[WorkflowSessionRowDAO, ...] = (
        _sidebar(session_id="side-1"),
        *_interleave(first=first_rows[:101], second=second_rows[:101]),
        _sidebar(session_id="side-2"),
        *_interleave(first=first_rows[101:], second=second_rows[101:]),
    )

    list_view: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
        snapshot=_snapshot(*interleaved_rows)
    )
    assert _visible_ids(snapshot=list_view) == [row.key.session_id for row in interleaved_rows]

    busy_rows: tuple[WorkflowSessionRowDAO, ...] = _workflow(
        orchestrator_id="orch-a",
        orchestrator_status="running",
        sub_agent_statuses=first_statuses[:-1] + ("pending",) * 5,
    )
    summary_view: WorkflowSessionSnapshotDAO = projector.observe_and_build_visible_snapshot(
        snapshot=_snapshot(
            _sidebar(session_id="side-1"),
            *_interleave(first=busy_rows[:101], second=second_rows[:101]),
            _sidebar(session_id="side-2"),
            *busy_rows[101:],
            *second_rows[101:],
        )
    )
    assert _visible_ids(snapshot=summary_view) == ["side-1", "orch-a", "orch-b", "side-2"]
    assert [row.sub_agent_counts for row in summary_view.rows] == [
        None,
        SubAgentCountsDAO(running=1, queued=5, failed=200),
        SubAgentCountsDAO(running=2, failed=200),
        None,
    ]
