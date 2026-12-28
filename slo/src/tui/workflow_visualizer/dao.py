"""What the lower pane shows of one agent besides its transcript (spec 124.a.2).

Transient display objects: they are built from what the loader read and never
persisted. ``AgentDetailsDAO`` owns which facts are shown, their order and wording.
"""

from __future__ import annotations

from typing import Literal, Optional, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

from src.agents.slo_agent.orchestrator.context_dao import OrchestratorContextDAO, SpawnContextDAO
from src.agents.slo_agent.orchestrator.dao import TERMINAL_STATUSES
from src.tui.workflow_visualizer_loader import ChildSessionSummaryDAO, OrchestratorNodeDAO
from src.tui.workflows.dao import WorkflowSessionKeyDAO

__all__ = ["AgentDetailsDAO", "AgentErrorOutputDAO", "AgentFactDAO", "AgentPaneView"]

AgentPaneView: TypeAlias = Literal["preview", "error_output", "details"]
"""Which view of the highlighted agent the lower pane shows."""

_SYSTEM_PROMPT_PREVIEW_CHARACTERS: int = 300
"""Most characters of a system prompt the details show before ``…``."""


class AgentErrorOutputDAO(BaseModel):
    """Captured stderr of one agent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: WorkflowSessionKeyDAO = Field(description="Agent that wrote the lines.")
    lines: tuple[str, ...] = Field(default=(), description="Lines in the order written.")


class AgentFactDAO(BaseModel):
    """One labelled line of the details view."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = Field(min_length=1, description="Name of the fact, such as 'Model'.")
    value: str = Field(description="Literal value; a fixed placeholder when unknown.")


class AgentDetailsDAO(BaseModel):
    """How one agent was started and, once it ended, why it ended."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: WorkflowSessionKeyDAO = Field(description="Agent these details describe.")
    is_launch_recorded: bool = Field(default=False, description="Whether launch data was found.")
    facts: tuple[AgentFactDAO, ...] = Field(default=(), description="Facts in display order.")
    prompt: str = Field(default="", description="Prompt that started the agent.")
    system_prompt_preview: str = Field(
        default="", description="First 300 characters, then '…' if there were more."
    )

    @classmethod
    def for_sub_agent(
        cls,
        *,
        key: WorkflowSessionKeyDAO,
        child: ChildSessionSummaryDAO,
        spawn_context: Optional[SpawnContextDAO],
        now_seconds: float,
    ) -> "AgentDetailsDAO":
        """Describe a sub-agent's launch, its activity while running and its end.

        Args:
            key (WorkflowSessionKeyDAO): Sub-agent the details belong to.
            child (ChildSessionSummaryDAO): Latest summary of that sub-agent.
            spawn_context (Optional[SpawnContextDAO]): Recorded launch; None when missing.
            now_seconds (float): Monotonic time, like ``child.last_stdout_at``.

        Returns:
            AgentDetailsDAO: Facts in display order, with the prompts of a recorded launch.
        """
        activity_facts: tuple[AgentFactDAO, ...] = (
            (
                AgentFactDAO(
                    label="Activity", value=cls._sub_agent_activity(child=child, now_seconds=now_seconds)
                ),
            )
            if child.status == "running"
            else ()
        )
        end_facts: tuple[AgentFactDAO, ...] = (
            (
                AgentFactDAO(
                    label="Exit code",
                    value=cls._text_or_placeholder(value=child.exit_code, placeholder="unknown"),
                ),
                AgentFactDAO(
                    label="Reason",
                    value=cls._text_or_placeholder(value=child.terminal_reason, placeholder="unknown"),
                ),
                AgentFactDAO(
                    label="Ended by",
                    value=cls._text_or_placeholder(value=child.terminated_by, placeholder="unknown"),
                ),
            )
            if child.status in TERMINAL_STATUSES
            else ()
        )
        if spawn_context is None:
            return cls(key=key, facts=activity_facts + end_facts)
        return cls(
            key=key,
            is_launch_recorded=True,
            facts=cls._spawn_facts(spawn_context=spawn_context) + activity_facts + end_facts,
            prompt=spawn_context.prompt,
            system_prompt_preview=cls._build_system_prompt_preview(system_prompt=spawn_context.system_prompt),
        )

    @classmethod
    def for_orchestrator(
        cls,
        *,
        key: WorkflowSessionKeyDAO,
        orchestrator: Optional[OrchestratorNodeDAO],
        orchestrator_context: Optional[OrchestratorContextDAO],
    ) -> "AgentDetailsDAO":
        """Describe the orchestrator's launch, its activity while running and its end.

        An attached orchestrator reports no state (``unknown``): it is a chat that has not
        ended, so it has neither activity nor end facts.

        Args:
            key (WorkflowSessionKeyDAO): Orchestrator the details belong to.
            orchestrator (Optional[OrchestratorNodeDAO]): Self-report; None when not read.
            orchestrator_context (Optional[OrchestratorContextDAO]): Recorded launch; None
                when missing.

        Returns:
            AgentDetailsDAO: Facts in display order, with the prompts of a recorded launch.
        """
        reported_facts: tuple[AgentFactDAO, ...] = (
            cls._orchestrator_reported_facts(orchestrator=orchestrator) if orchestrator is not None else ()
        )
        if orchestrator_context is None:
            return cls(key=key, facts=reported_facts)
        launch_facts: tuple[AgentFactDAO, ...] = (
            AgentFactDAO(
                label="Model",
                value=cls._text_or_placeholder(value=orchestrator_context.model, placeholder="(unset)"),
            ),
            AgentFactDAO(label="Recorded", value=orchestrator_context.recorded_at),
        )
        return cls(
            key=key,
            is_launch_recorded=True,
            facts=launch_facts + reported_facts,
            prompt=orchestrator_context.user_prompt,
            system_prompt_preview=cls._build_system_prompt_preview(
                system_prompt=orchestrator_context.system_prompt
            ),
        )

    @classmethod
    def _spawn_facts(cls, *, spawn_context: SpawnContextDAO) -> tuple[AgentFactDAO, ...]:
        """Return the launch facts of a sub-agent; unset values were inherited."""
        return (
            AgentFactDAO(label="Task ID", value=spawn_context.task_id),
            AgentFactDAO(
                label="Model",
                value=cls._text_or_placeholder(value=spawn_context.model, placeholder="(inherited)"),
            ),
            AgentFactDAO(
                label="Reasoning level",
                value=cls._text_or_placeholder(value=spawn_context.reasoning_level, placeholder="default"),
            ),
            AgentFactDAO(
                label="Inactivity timeout", value=f"{spawn_context.inactivity_timeout_seconds:.1f}s"
            ),
            AgentFactDAO(
                label="Working directory",
                value=cls._text_or_placeholder(value=spawn_context.cwd, placeholder="(inherited)"),
            ),
        )

    @classmethod
    def _sub_agent_activity(cls, *, child: ChildSessionSummaryDAO, now_seconds: float) -> str:
        """Return liveness, heartbeat phase and the age of the last output, in whole seconds."""
        output: str = (
            f"output {max(0, int(now_seconds - child.last_stdout_at))}s ago"
            if child.last_stdout_at is not None
            else "output unknown"
        )
        return " · ".join(
            (
                cls._text_or_placeholder(value=child.liveness_state, placeholder="unknown"),
                cls._text_or_placeholder(value=child.heartbeat_phase, placeholder="awaiting heartbeat"),
                output,
            )
        )

    @classmethod
    def _orchestrator_reported_facts(cls, *, orchestrator: OrchestratorNodeDAO) -> tuple[AgentFactDAO, ...]:
        """Return the activity of a running orchestrator or the end of an ended one."""
        if orchestrator.state == "running":
            return (AgentFactDAO(label="Activity", value=orchestrator.phase),)
        if orchestrator.state in TERMINAL_STATUSES:
            return (
                AgentFactDAO(
                    label="Exit code",
                    value=cls._text_or_placeholder(value=orchestrator.exit_code, placeholder="unknown"),
                ),
                AgentFactDAO(label="Reason", value=orchestrator.state),
            )
        return ()

    @staticmethod
    def _text_or_placeholder(*, value: Optional[str | int], placeholder: str) -> str:
        """Return the recorded value literally, zero included, or the placeholder when it is None."""
        return placeholder if value is None else str(value)

    @staticmethod
    def _build_system_prompt_preview(*, system_prompt: str) -> str:
        """Return the first 300 characters, then ``…`` if there were more."""
        if len(system_prompt) <= _SYSTEM_PROMPT_PREVIEW_CHARACTERS:
            return system_prompt
        return system_prompt[:_SYSTEM_PROMPT_PREVIEW_CHARACTERS] + "…"
