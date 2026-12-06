"""Shared channel-anchor and turn-terminal history policy."""

from typing import get_args

from src.agents.slo_agent.history.dao import (
    CHANNEL_MESSAGE_ANCHOR_KINDS,
    TURN_TERMINAL_EVENT_KINDS,
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history import projector


def test_anchored_channel_message_id_covers_only_anchor_kinds() -> None:
    for kind in get_args(HistoryEventKind):
        for value in ("m1", "", 123, None):
            event = SessionHistoryEventDAO(
                session_id="s",
                kind=kind,
                payload=SessionHistoryEventPayloadDAO(metadata={"channel_message_id": value}),
            )
            expected = "m1" if kind in CHANNEL_MESSAGE_ANCHOR_KINDS and value == "m1" else None
            assert event.anchored_channel_message_id() == expected


def test_turn_terminal_kinds_are_the_single_history_set() -> None:
    assert TURN_TERMINAL_EVENT_KINDS == {"run_completed", "run_aborted", "run_failed"}
    assert not hasattr(projector, "_TERMINAL_KINDS")
