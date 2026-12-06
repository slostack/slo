"""Read-only, anchored post-turn tool-event observation for channel JSON output."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Optional, cast
from uuid import UUID

from src.agents.slo_agent.history.dao import (
    TURN_TERMINAL_EVENT_KINDS,
    HistoryObservationWindowDAO,
    SessionHistoryEventDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.channels.dao import ChannelMessageDAO
from src.cli.channel_wire import (
    IntermediateObservationDAO,
    IntermediateToolEventDAO,
    IntermediateUnavailableReason,
    IntermediateToolEventKind,
)

_TOOL_KINDS = frozenset({"tool_call", "tool_output_update", "tool_result"})


class ChannelPromptObserver:
    """Evaluate prompt ownership from bounded active history without modifying either store."""

    def __init__(self, *, history_store: FilesystemSessionHistoryStore) -> None:
        """Borrow a read-only history store for one command's lifetime."""
        self._history_store = history_store

    async def observe_messages(
        self, *, messages: Sequence[ChannelMessageDAO]
    ) -> dict[UUID, Optional[IntermediateObservationDAO]]:
        """Return one verdict per row, reading at most one window per eligible session."""
        observations: dict[UUID, Optional[IntermediateObservationDAO]] = {}
        windows: dict[str, HistoryObservationWindowDAO] = {}
        for message in messages:
            if message.message_type != "prompt" or message.recipient_id != message.agent_session_id:
                observations[message.id] = None
                continue
            if message.cancelled_at is not None:
                observations[message.id] = self._unavailable(reason="cancelled")
                continue
            if message.accepted_at is None:
                observations[message.id] = self._unavailable(reason="not_accepted")
                continue
            session_id: str = str(message.agent_session_id)
            if session_id not in windows:
                try:
                    windows[session_id] = await self._history_store.load_observation_window(
                        session_id=session_id
                    )
                except (ValueError, OSError):
                    windows[session_id] = HistoryObservationWindowDAO.unavailable()
            observations[message.id] = self.evaluate(message=message, window=windows[session_id])
        return observations

    @classmethod
    def _unavailable(
        cls,
        *,
        reason: IntermediateUnavailableReason,
        anchor_kind: Optional[Literal["user_message", "steering_message"]] = None,
    ) -> IntermediateObservationDAO:
        """Build an unavailable verdict with no misleading partial event list."""
        return IntermediateObservationDAO(
            availability="unavailable", reason=reason, anchor_kind=anchor_kind, events=[]
        )

    @classmethod
    def evaluate(
        cls, *, message: ChannelMessageDAO, window: HistoryObservationWindowDAO
    ) -> IntermediateObservationDAO:
        """Decide attribution in guard order; never infer ownership from time or proximity."""
        if message.cancelled_at is not None:
            return cls._unavailable(reason="cancelled")
        if message.accepted_at is None:
            return cls._unavailable(reason="not_accepted")
        if window.availability == "unavailable":
            return cls._unavailable(reason="history_unavailable")
        if window.availability == "empty":
            return cls._unavailable(reason="history_empty")
        anchors: list[SessionHistoryEventDAO] = [
            event
            for event in window.events
            if event.session_id == str(message.agent_session_id)
            and event.anchored_channel_message_id() == str(message.id)
        ]
        if not anchors:
            return cls._unavailable(reason="truncated" if window.truncated else "no_anchor")
        if len(anchors) != 1:
            return cls._unavailable(reason="ambiguous_anchor")
        anchor: SessionHistoryEventDAO = anchors[0]
        if anchor.kind == "slash_command":
            return cls._unavailable(reason="slash_command")
        if anchor.kind == "steering_message":
            return cls._unavailable(reason="steering_turn_shared", anchor_kind="steering_message")
        if anchor.turn_id is None:
            return cls._unavailable(reason="no_anchor")
        terminals: list[SessionHistoryEventDAO] = [
            event
            for event in window.events
            if event.session_id == anchor.session_id
            and event.turn_id == anchor.turn_id
            and event.kind in TURN_TERMINAL_EVENT_KINDS
            and event.sequence > anchor.sequence
        ]
        if not terminals:
            return cls._unavailable(reason="turn_not_terminal", anchor_kind="user_message")
        terminal: SessionHistoryEventDAO = min(terminals, key=lambda event: event.sequence)
        span: list[SessionHistoryEventDAO] = [
            event for event in window.events if anchor.sequence <= event.sequence <= terminal.sequence
        ]
        sequences: set[int] = {event.sequence for event in span}
        if len(span) != terminal.sequence - anchor.sequence + 1 or len(sequences) != len(span):
            return cls._unavailable(reason="truncated", anchor_kind="user_message")
        if any(event.turn_id == anchor.turn_id and event.kind == "steering_message" for event in span):
            return cls._unavailable(reason="steering_turn_shared", anchor_kind="user_message")
        if terminal.kind == "run_failed":
            return cls._unavailable(reason="retry_link_unproven", anchor_kind="user_message")
        events: list[IntermediateToolEventDAO] = [
            IntermediateToolEventDAO(
                event_id=event.event_id,
                turn_id=anchor.turn_id,
                sequence=event.sequence,
                recorded_at=event.recorded_at,
                kind=cast(IntermediateToolEventKind, event.kind),
                tool_name=event.payload.tool_name,
                tool_call_id=event.payload.tool_call_id,
            )
            for event in sorted(span, key=lambda item: item.sequence)
            if event.turn_id == anchor.turn_id and event.kind in _TOOL_KINDS
        ]
        return IntermediateObservationDAO(
            availability="available", reason=None, anchor_kind="user_message", events=events
        )
