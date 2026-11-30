"""A8: TurnOutcomeTracker maps a turn's stream events and errors to its outcome (113.a.2.4 §6.4).

The events are real ``AgentStreamEventDAO`` values, the type ``session.invoke`` yields.
The expected outcomes match what ``TuiTurnRunner.run`` produced before the extraction.
"""

from __future__ import annotations

import httpx
import openai
import pytest

from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO, TurnOutcomeTracker
from src.agents.slo_agent.events.stream import AgentStreamEventDAO, StreamEventKind


def _event(*, kind: StreamEventKind, content: str | None = None) -> AgentStreamEventDAO:
    """Build one real stream event."""
    return AgentStreamEventDAO(kind=kind, content=content)


def _observe_all(*, tracker: TurnOutcomeTracker, events: list[AgentStreamEventDAO]) -> None:
    """Feed the events to the tracker in stream order."""
    for event in events:
        tracker.observe(event=event)


def _rate_limit_error() -> openai.RateLimitError:
    """Build a real provider rate-limit error, whose message is already user-ready."""
    request = httpx.Request(method="POST", url="https://api.openai.com/v1/responses")
    response = httpx.Response(status_code=429, request=request)
    return openai.RateLimitError(message="Your plan quota is exhausted.", response=response, body=None)


class TestOutcomeFromStreamEvents:
    """Terminal stream events set the status; other events leave the outcome unchanged."""

    @pytest.mark.parametrize(
        ("events", "expected"),
        [
            pytest.param(
                [_event(kind="text_delta"), _event(kind="run_completed", content="final answer")],
                TurnOutcomeDAO(status="completed", final_text="final answer"),
                id="run_completed_keeps_final_text",
            ),
            pytest.param(
                [_event(kind="run_completed")],
                TurnOutcomeDAO(status="completed", final_text=""),
                id="run_completed_without_content_has_empty_final_text",
            ),
            pytest.param(
                [_event(kind="run_aborted", content="<aborted>")],
                TurnOutcomeDAO(status="aborted"),
                id="run_aborted_is_aborted_without_error",
            ),
            pytest.param(
                [_event(kind="run_failed", content="provider down")],
                TurnOutcomeDAO(status="failed", error="provider down"),
                id="run_failed_carries_its_content_as_error",
            ),
            pytest.param(
                [_event(kind="run_failed")],
                TurnOutcomeDAO(status="failed", error="run failed"),
                id="run_failed_without_content_uses_default_error",
            ),
            pytest.param(
                [_event(kind="recovery_started"), _event(kind="recovery_exhausted", content="gave up")],
                TurnOutcomeDAO(status="failed", error="gave up"),
                id="recovery_exhausted_is_failed",
            ),
            pytest.param(
                [_event(kind="text_delta"), _event(kind="text_end")],
                TurnOutcomeDAO(status="not_started"),
                id="stream_ending_without_terminal_event_stays_not_started",
            ),
        ],
    )
    def test_outcome_when_stream_events_are_observed(
        self, events: list[AgentStreamEventDAO], expected: TurnOutcomeDAO
    ) -> None:
        """The outcome reflects the terminal event, or stays at its initial value without one."""
        tracker: TurnOutcomeTracker = TurnOutcomeTracker()

        _observe_all(tracker=tracker, events=events)

        assert tracker.outcome() == expected

    def test_outcome_is_aborted_when_run_is_cancelled(self) -> None:
        """A cancelled run is recorded as aborted, with no error line."""
        tracker: TurnOutcomeTracker = TurnOutcomeTracker()
        _observe_all(tracker=tracker, events=[_event(kind="text_delta")])

        tracker.record_cancelled()

        assert tracker.outcome() == TurnOutcomeDAO(status="aborted")


class TestOutcomeFromRecordedErrors:
    """An exception is 'not_started' before the first event and 'failed' after it."""

    @pytest.mark.parametrize(
        ("started", "events", "error", "expected"),
        [
            pytest.param(
                False,
                [],
                ValueError("no model configured"),
                TurnOutcomeDAO(status="not_started", error="configuration error: no model configured"),
                id="config_error_before_first_event_is_not_started",
            ),
            pytest.param(
                False,
                [],
                RuntimeError("socket closed"),
                TurnOutcomeDAO(status="not_started", error="RuntimeError: socket closed"),
                id="error_before_first_event_is_not_started",
            ),
            pytest.param(
                True,
                [_event(kind="text_delta")],
                RuntimeError("socket closed"),
                TurnOutcomeDAO(status="failed", error="RuntimeError: socket closed"),
                id="error_after_first_event_is_failed",
            ),
            pytest.param(
                True,
                [_event(kind="text_delta")],
                ValueError("bad route"),
                TurnOutcomeDAO(status="failed", error="configuration error: bad route"),
                id="config_error_after_first_event_is_failed",
            ),
            pytest.param(
                True,
                [_event(kind="text_delta")],
                RuntimeError("x" * 400),
                TurnOutcomeDAO(status="failed", error=f"RuntimeError: {'x' * 300}…"),
                id="long_message_is_capped_at_300_characters",
            ),
            pytest.param(
                True,
                [_event(kind="text_delta")],
                RuntimeError("first line\nsecond line"),
                TurnOutcomeDAO(status="failed", error="RuntimeError: first line"),
                id="multi_line_message_keeps_first_line",
            ),
            pytest.param(
                True,
                [_event(kind="text_delta")],
                RuntimeError(),
                TurnOutcomeDAO(status="failed", error="RuntimeError: RuntimeError()"),
                id="empty_message_falls_back_to_repr",
            ),
            pytest.param(
                True,
                [_event(kind="text_delta")],
                _rate_limit_error(),
                TurnOutcomeDAO(status="failed", error="Your plan quota is exhausted."),
                id="user_ready_provider_error_has_no_type_prefix",
            ),
        ],
    )
    def test_outcome_when_error_is_recorded(
        self,
        started: bool,
        events: list[AgentStreamEventDAO],
        error: BaseException,
        expected: TurnOutcomeDAO,
    ) -> None:
        """The recorded error sets the status and error line the caller reports."""
        tracker: TurnOutcomeTracker = TurnOutcomeTracker()
        _observe_all(tracker=tracker, events=events)

        tracker.record_error(started=started, error=error)

        assert tracker.outcome() == expected
