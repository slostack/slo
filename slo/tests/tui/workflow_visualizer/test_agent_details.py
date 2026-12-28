"""Which facts the details view shows for each kind of agent, and in which words (spec 124.a.2 §4.2)."""

from __future__ import annotations

from typing import Optional

import pytest

from src.agents.slo_agent.orchestrator.context_dao import OrchestratorContextDAO, SpawnContextDAO
from src.tui.workflow_visualizer.dao import AgentDetailsDAO
from src.tui.workflow_visualizer_loader import ChildSessionSummaryDAO, OrchestratorNodeDAO
from src.tui.workflows.dao import WorkflowSessionKeyDAO

NOW_SECONDS: float = 1_000.0
"""Monotonic time at which every sub-agent's details are built."""

RECORDED_AT: str = "2026-01-01T00:00:00+00:00"
"""When the recorded launches were written."""

CHILD_KEY: WorkflowSessionKeyDAO = WorkflowSessionKeyDAO(
    orchestrator_session_id="parent-1", session_id="child-a"
)
ORCHESTRATOR_KEY: WorkflowSessionKeyDAO = WorkflowSessionKeyDAO(
    orchestrator_session_id="parent-1", session_id="parent-1"
)

FULL_SPAWN_CONTEXT: SpawnContextDAO = SpawnContextDAO(
    task_id="task-7",
    prompt="Run [bold]e2e[/bold]",
    model="model-b",
    reasoning_level="high",
    cwd="/work",
    inactivity_timeout_seconds=7200.0,
    system_prompt="You test.",
    recorded_at=RECORDED_AT,
)
INHERITING_SPAWN_CONTEXT: SpawnContextDAO = SpawnContextDAO(
    task_id="task-7",
    prompt="",
    inactivity_timeout_seconds=90.0,
    system_prompt="",
    recorded_at=RECORDED_AT,
)


def _child(
    *,
    status: str,
    liveness_state: Optional[str] = None,
    heartbeat_phase: Optional[str] = None,
    last_stdout_at: Optional[float] = None,
    exit_code: Optional[int] = None,
    terminal_reason: Optional[str] = None,
    terminated_by: Optional[str] = None,
) -> ChildSessionSummaryDAO:
    """Build one sub-agent summary with only the values a case names."""
    return ChildSessionSummaryDAO(
        session_id="child-a",
        status=status,
        liveness_state=liveness_state,
        heartbeat_phase=heartbeat_phase,
        last_stdout_at=last_stdout_at,
        exit_code=exit_code,
        terminal_reason=terminal_reason,
        terminated_by=terminated_by,
    )


def _facts(*, details: AgentDetailsDAO) -> list[tuple[str, str]]:
    """Return the facts as label and value pairs, in display order."""
    return [(fact.label, fact.value) for fact in details.facts]


@pytest.mark.parametrize(
    ("child", "spawn_context", "facts"),
    [
        pytest.param(
            _child(status="failed", exit_code=7, terminal_reason="operator_abort", terminated_by="watchdog"),
            FULL_SPAWN_CONTEXT,
            [
                ("Task ID", "task-7"),
                ("Model", "model-b"),
                ("Reasoning level", "high"),
                ("Inactivity timeout", "7200.0s"),
                ("Working directory", "/work"),
                ("Exit code", "7"),
                ("Reason", "operator_abort"),
                ("Ended by", "watchdog"),
            ],
            id="ended-with-everything-recorded",
        ),
        pytest.param(
            _child(status="pending"),
            INHERITING_SPAWN_CONTEXT,
            [
                ("Task ID", "task-7"),
                ("Model", "(inherited)"),
                ("Reasoning level", "default"),
                ("Inactivity timeout", "90.0s"),
                ("Working directory", "(inherited)"),
            ],
            id="pending-with-inherited-values",
        ),
        pytest.param(
            _child(status="completed", exit_code=0),
            None,
            [("Exit code", "0"), ("Reason", "unknown"), ("Ended by", "unknown")],
            id="completed-without-launch",
        ),
        pytest.param(
            _child(status="aborted"),
            None,
            [("Exit code", "unknown"), ("Reason", "unknown"), ("Ended by", "unknown")],
            id="aborted-with-nothing-recorded",
        ),
        pytest.param(
            _child(
                status="running",
                liveness_state="healthy",
                heartbeat_phase="streaming",
                last_stdout_at=NOW_SECONDS - 12.9,
                exit_code=7,
            ),
            None,
            [("Activity", "healthy · streaming · output 12s ago")],
            id="running",
        ),
        pytest.param(
            _child(status="running"),
            None,
            [("Activity", "unknown · awaiting heartbeat · output unknown")],
            id="running-without-activity",
        ),
        pytest.param(
            _child(status="running", liveness_state="healthy", last_stdout_at=NOW_SECONDS + 5.0),
            None,
            [("Activity", "healthy · awaiting heartbeat · output 0s ago")],
            id="running-with-output-in-the-future",
        ),
    ],
)
def test_facts_of_a_sub_agent(
    child: ChildSessionSummaryDAO, spawn_context: Optional[SpawnContextDAO], facts: list[tuple[str, str]]
) -> None:
    """Launch facts need a recorded launch; activity needs a running agent; end facts an ended one."""
    details: AgentDetailsDAO = AgentDetailsDAO.for_sub_agent(
        key=CHILD_KEY, child=child, spawn_context=spawn_context, now_seconds=NOW_SECONDS
    )

    assert _facts(details=details) == facts
    assert details.key == CHILD_KEY
    assert details.is_launch_recorded is (spawn_context is not None)
    assert details.prompt == (spawn_context.prompt if spawn_context is not None else "")
    assert details.system_prompt_preview == (spawn_context.system_prompt if spawn_context is not None else "")


@pytest.mark.parametrize(
    ("orchestrator", "model", "is_launch_recorded", "facts"),
    [
        pytest.param(
            OrchestratorNodeDAO(session_id="parent-1", state="failed", exit_code=7),
            "model-a",
            True,
            [
                ("Model", "model-a"),
                ("Recorded", RECORDED_AT),
                ("Exit code", "7"),
                ("Reason", "failed"),
            ],
            id="failed",
        ),
        pytest.param(
            OrchestratorNodeDAO(session_id="parent-1", state="completed", exit_code=0),
            None,
            True,
            [
                ("Model", "(unset)"),
                ("Recorded", RECORDED_AT),
                ("Exit code", "0"),
                ("Reason", "completed"),
            ],
            id="completed-without-model",
        ),
        pytest.param(
            OrchestratorNodeDAO(session_id="parent-1", state="aborted"),
            None,
            False,
            [("Exit code", "unknown"), ("Reason", "aborted")],
            id="aborted-without-launch",
        ),
        pytest.param(
            OrchestratorNodeDAO(session_id="parent-1", state="running", phase="streaming"),
            None,
            False,
            [("Activity", "streaming")],
            id="running",
        ),
        pytest.param(
            OrchestratorNodeDAO(session_id="parent-1", state="unknown"),
            "model-a",
            True,
            [("Model", "model-a"), ("Recorded", RECORDED_AT)],
            id="attached",
        ),
        pytest.param(None, None, False, [], id="nothing-known"),
    ],
)
def test_facts_of_an_orchestrator(
    orchestrator: Optional[OrchestratorNodeDAO],
    model: Optional[str],
    is_launch_recorded: bool,
    facts: list[tuple[str, str]],
) -> None:
    """An attached orchestrator reports no state, so it has neither activity nor end facts."""
    orchestrator_context: Optional[OrchestratorContextDAO] = (
        OrchestratorContextDAO(
            system_prompt="You lead.", user_prompt="Ship it", model=model, recorded_at=RECORDED_AT
        )
        if is_launch_recorded
        else None
    )

    details: AgentDetailsDAO = AgentDetailsDAO.for_orchestrator(
        key=ORCHESTRATOR_KEY, orchestrator=orchestrator, orchestrator_context=orchestrator_context
    )

    assert _facts(details=details) == facts
    assert details.key == ORCHESTRATOR_KEY
    assert details.is_launch_recorded is is_launch_recorded
    assert details.prompt == ("Ship it" if is_launch_recorded else "")
    assert details.system_prompt_preview == ("You lead." if is_launch_recorded else "")


@pytest.mark.parametrize(
    ("length", "preview"),
    [(300, "s" * 300), (301, "s" * 300 + "…")],
    ids=["at-the-limit", "over-the-limit"],
)
def test_system_prompt_preview_is_cut_after_300_characters(length: int, preview: str) -> None:
    """Both factories shorten a longer system prompt the same way and mark that they did."""
    system_prompt: str = "s" * length

    sub_agent: AgentDetailsDAO = AgentDetailsDAO.for_sub_agent(
        key=CHILD_KEY,
        child=_child(status="running"),
        spawn_context=FULL_SPAWN_CONTEXT.model_copy(update={"system_prompt": system_prompt}),
        now_seconds=NOW_SECONDS,
    )
    orchestrator: AgentDetailsDAO = AgentDetailsDAO.for_orchestrator(
        key=ORCHESTRATOR_KEY,
        orchestrator=None,
        orchestrator_context=OrchestratorContextDAO(
            system_prompt=system_prompt, user_prompt="", model=None, recorded_at=RECORDED_AT
        ),
    )

    assert sub_agent.system_prompt_preview == preview
    assert orchestrator.system_prompt_preview == preview
