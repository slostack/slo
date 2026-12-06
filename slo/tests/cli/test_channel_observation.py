"""Pure ordered decision-table checks for correlated channel observations."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    HistoryObservationAvailability,
    HistoryObservationWindowDAO,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.channels.dao import ChannelMessageDAO
from src.cli.channel_observation import ChannelPromptObserver


def test_evaluate_decision_table() -> None:
    message_id, session_id = uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    message = ChannelMessageDAO(
        id=message_id,
        agent_session_id=session_id,
        sender_id=uuid4(),
        recipient_id=session_id,
        sender_name="sender",
        recipient_name="agent",
        message_type="prompt",
        message_contents="secret",
        message_index=1,
        sent_at=now,
        created_at=now,
        accepted_at=now,
        forced_at=None,
        in_reply_to_id=None,
        channel_id=None,
        cancelled_at=None,
        cancel_reason=None,
        coalesce_key=None,
    )

    def event(
        kind: HistoryEventKind, sequence: int, *, turn_id: str | None = "t1", anchor: bool = False
    ) -> SessionHistoryEventDAO:
        return SessionHistoryEventDAO(
            session_id=str(session_id),
            turn_id=turn_id,
            kind=kind,
            sequence=sequence,
            payload=SessionHistoryEventPayloadDAO(
                metadata={"channel_message_id": str(message_id)} if anchor else {},
                tool_name="bash",
                tool_call_id="call",
                tool_input={"secret": "argument"},
            ),
        )

    def window(
        *events: SessionHistoryEventDAO,
        availability: HistoryObservationAvailability = "available",
        truncated: bool = False,
    ) -> HistoryObservationWindowDAO:
        return HistoryObservationWindowDAO(
            events=events, revision="r", truncated=truncated, availability=availability
        )

    user = event("user_message", 1, anchor=True)
    done = event("run_completed", 3)
    failed = event("run_failed", 3)
    steered = event("steering_message", 2, anchor=True)
    other_steering = steered.model_copy(
        update={"payload": SessionHistoryEventPayloadDAO(metadata={"channel_message_id": str(uuid4())})}
    )
    cases = [
        (message.model_copy(update={"cancelled_at": now}), window(user, done), "cancelled", None),
        (message.model_copy(update={"accepted_at": None}), window(user, done), "not_accepted", None),
        (message, window(availability="empty"), "history_empty", None),
        (message, window(availability="unavailable"), "history_unavailable", None),
        (message, window(truncated=True), "truncated", None),
        (message, window(), "no_anchor", None),
        (message, window(user, event("user_message", 2, anchor=True)), "ambiguous_anchor", None),
        (message, window(steered), "steering_turn_shared", "steering_message"),
        (message, window(event("slash_command", 1, anchor=True)), "slash_command", None),
        (message, window(event("user_message", 1, turn_id=None, anchor=True)), "no_anchor", None),
        (message, window(user), "turn_not_terminal", "user_message"),
        (message, window(user, done), "truncated", "user_message"),
        (message, window(user, other_steering, done), "steering_turn_shared", "user_message"),
        (message, window(user, event("steering_message", 2), done), "steering_turn_shared", "user_message"),
        (message, window(user, event("steering_message", 2), failed), "steering_turn_shared", "user_message"),
        (message, window(user, event("tool_call", 2), failed), "retry_link_unproven", "user_message"),
    ]
    for row, observed, reason, anchor_kind in cases:
        verdict = ChannelPromptObserver.evaluate(message=row, window=observed)
        assert (verdict.availability, verdict.reason, verdict.anchor_kind, verdict.events) == (
            "unavailable",
            reason,
            anchor_kind,
            [],
        )
    for kind in ("run_aborted", "run_completed"):
        verdict = ChannelPromptObserver.evaluate(
            message=message, window=window(user, event("tool_call", 2), event(kind, 3))
        )
        assert verdict.availability == "available" and verdict.reason is None
        assert [item.kind for item in verdict.events] == ["tool_call"]
        assert "secret" not in verdict.model_dump_json()
    zero_tools = ChannelPromptObserver.evaluate(
        message=message, window=window(user, event("run_completed", 2))
    )
    assert zero_tools.availability == "available" and zero_tools.events == []
