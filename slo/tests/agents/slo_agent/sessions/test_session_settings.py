"""The session reports its settings and owns the reasoning-level support decision (113.a.2.5).

Sessions are built from ``SessionConfigDAO`` with a real history root under ``tmp_path``;
switching the reasoning level builds no agent and calls no network.
"""

from __future__ import annotations

from pathlib import Path

from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import ReasoningLevelSwitchOutcomeDAO, SloAgentSession
from src.channels.dao import SessionSettingsDAO

_MODEL: str = "claude-sonnet-4-6"
_UNSUPPORTED_LEVEL: str = "xhigh"  # supported by claude-opus-4-8, not by claude-sonnet-4-6


def _build_session(*, tmp_path: Path) -> SloAgentSession:
    """Build a real session that allows reasoning switches.

    Args:
        tmp_path (Path): Test-scoped directory for the workdir and history root.

    Returns:
        SloAgentSession: A lazily initialized session on ``_MODEL``.
    """
    return SloAgentSession.build(
        config=SessionConfigDAO(workdir=tmp_path, model_name=_MODEL, history_root=tmp_path / "history")
    )


class TestCurrentSettings:
    """``current_settings`` is the model and level the next turn runs with."""

    def test_reports_the_active_model_and_reasoning_level(self, tmp_path: Path) -> None:
        """The value matches the session's active model and level."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)

        settings: SessionSettingsDAO = session.current_settings()

        assert settings == SessionSettingsDAO(
            model_name=session.active_model_name, reasoning_level=session.active_reasoning_level
        )


class TestApplyReasoningLevel:
    """``apply_reasoning_level`` applies a supported level and refuses an unsupported one."""

    def test_a_supported_level_is_applied(self, tmp_path: Path) -> None:
        """The level is in force afterwards and the outcome says it was applied."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)

        outcome: ReasoningLevelSwitchOutcomeDAO = session.apply_reasoning_level(reasoning_level="low")

        assert outcome == ReasoningLevelSwitchOutcomeDAO(applied=True, reasoning_level="low")
        assert session.active_reasoning_level == "low"

    def test_an_unsupported_level_is_refused_and_the_level_is_unchanged(self, tmp_path: Path) -> None:
        """The refusal names the level and the model; the session keeps its level."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)
        before: str = session.active_reasoning_level

        outcome: ReasoningLevelSwitchOutcomeDAO = session.apply_reasoning_level(
            reasoning_level=_UNSUPPORTED_LEVEL  # type: ignore[arg-type]
        )

        assert outcome.applied is False
        assert outcome.reasoning_level == before
        assert outcome.refusal_reason == f"{_UNSUPPORTED_LEVEL} is not supported by {_MODEL}."
        assert session.active_reasoning_level == before
