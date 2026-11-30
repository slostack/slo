"""``record_slash_command`` writes the desktop command record (113.a.2.6 §5).

Real filesystem history store under ``tmp_path``; no storage is mocked.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.messages import BaseMessage

from src.agents.slo_agent.history.dao import SessionHistoryEventDAO
from src.agents.slo_agent.history.projector import SessionHistoryProjector
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import SessionSettingsDAO


def _build_session(*, tmp_path: Path, session_id: str | None = None) -> SloAgentSession:
    """Build a history-backed lazy session rooted under ``tmp_path``.

    Args:
        tmp_path (Path): Test-scoped directory for the history root.
        session_id (str | None): Optional fixed session id for resume tests.

    Returns:
        SloAgentSession: Session with history enabled on a tmp root.
    """
    return SloAgentSession.build(
        config=SessionConfigDAO(workdir=tmp_path, history_root=tmp_path / "history", session_id=session_id)
    )


async def _slash_events(*, session: SloAgentSession) -> list[SessionHistoryEventDAO]:
    """Return the persisted ``slash_command`` events of a session.

    Args:
        session (SloAgentSession): Session whose history is read.

    Returns:
        list[SessionHistoryEventDAO]: The slash command events in append order.
    """
    assert session.history_store is not None
    events: list[SessionHistoryEventDAO] = await session.history_store.load_events(
        session_id=session.session_id
    )
    return [event for event in events if event.kind == "slash_command"]


class TestRecordSlashCommand:
    """One command becomes one event in a fresh turn, written once per channel message."""

    @pytest.mark.asyncio
    async def test_writes_one_event_with_the_command_record_fields(self, tmp_path: Path) -> None:
        """Command line, result text and metadata land in the payload."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)

        persisted: bool = await session.record_slash_command(
            command_line="/model gpt-5",
            result_text="Model set.",
            status="refused",
            channel_message_id="row-1",
            restore_draft="/model gpt-5",
        )

        assert persisted is True
        (event,) = await _slash_events(session=session)
        assert event.turn_id is not None
        assert event.payload.content == "/model gpt-5"
        assert event.payload.message == "Model set."
        recorded: dict[str, object] = {
            key: event.payload.metadata[key]
            for key in ("channel_message_id", "command_status", "restore_draft")
        }
        assert recorded == {
            "channel_message_id": "row-1",
            "command_status": "refused",
            "restore_draft": "/model gpt-5",
        }

    @pytest.mark.asyncio
    async def test_omits_restore_draft_when_not_given(self, tmp_path: Path) -> None:
        """The optional draft key is absent, not null."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)

        await session.record_slash_command(
            command_line="/help", result_text="ok", status="completed", channel_message_id="row-1"
        )

        (event,) = await _slash_events(session=session)
        assert "restore_draft" not in event.payload.metadata
        assert event.payload.metadata["command_status"] == "completed"

    @pytest.mark.asyncio
    async def test_is_idempotent_on_channel_message_id(self, tmp_path: Path) -> None:
        """A re-delivered row writes nothing new."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)

        first: bool = await session.record_slash_command(
            command_line="/help", result_text="ok", status="completed", channel_message_id="row-1"
        )
        second: bool = await session.record_slash_command(
            command_line="/help", result_text="ok", status="completed", channel_message_id="row-1"
        )

        assert (first, second) == (True, False)
        assert len(await _slash_events(session=session)) == 1

    @pytest.mark.asyncio
    async def test_idempotency_survives_a_restart(self, tmp_path: Path) -> None:
        """The seen set reseeds from the persisted log after a crash."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)
        await session.record_slash_command(
            command_line="/help", result_text="ok", status="completed", channel_message_id="row-1"
        )

        resumed: SloAgentSession = _build_session(tmp_path=tmp_path, session_id=session.session_id)
        duplicate: bool = await resumed.record_slash_command(
            command_line="/help", result_text="ok", status="completed", channel_message_id="row-1"
        )

        assert duplicate is False
        assert len(await _slash_events(session=resumed)) == 1

    @pytest.mark.asyncio
    async def test_history_disabled_is_a_noop(self, tmp_path: Path) -> None:
        """Sessions without history skip the write and return False."""
        session: SloAgentSession = SloAgentSession.build(
            config=SessionConfigDAO(workdir=tmp_path, enable_history=False)
        )

        persisted: bool = await session.record_slash_command(
            command_line="/help", result_text="ok", status="completed", channel_message_id="row-1"
        )

        assert persisted is False

    @pytest.mark.asyncio
    async def test_record_never_reaches_model_context(self, tmp_path: Path) -> None:
        """The projector skips the command record, even though its turn is a lone event."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)
        await session.record_slash_command(
            command_line="/help", result_text="ok", status="completed", channel_message_id="row-1"
        )
        assert session.history_store is not None
        events: list[SessionHistoryEventDAO] = await session.history_store.load_events(
            session_id=session.session_id
        )

        messages: list[BaseMessage] = await SessionHistoryProjector.build_message_history(events=events)

        assert messages == []
        assert SessionHistoryProjector.context_events(events=events) == []


async def _events_of_kind(*, session: SloAgentSession, kind: str) -> list[SessionHistoryEventDAO]:
    """Return the persisted events of one kind, in append order.

    Args:
        session (SloAgentSession): Session whose history is read.
        kind (str): History event kind to select.

    Returns:
        list[SessionHistoryEventDAO]: The matching events.
    """
    assert session.history_store is not None
    events: list[SessionHistoryEventDAO] = await session.history_store.load_events(
        session_id=session.session_id
    )
    return [event for event in events if event.kind == kind]


class TestRecordSlashCommandStarted:
    """113.a.2.7 §3: a command start is one display-only event per channel message."""

    @pytest.mark.asyncio
    async def test_writes_one_start_event_with_line_and_message_id(self, tmp_path: Path) -> None:
        """The start carries the command line and the channel message id, in a fresh turn."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)

        persisted: bool = await session.record_slash_command_started(
            command_line="/compact", channel_message_id="row-1"
        )

        assert persisted is True
        (event,) = await _events_of_kind(session=session, kind="slash_command_started")
        assert event.turn_id is not None
        assert event.payload.content == "/compact"
        assert event.payload.metadata["channel_message_id"] == "row-1"

    @pytest.mark.asyncio
    async def test_is_idempotent_also_after_a_restart(self, tmp_path: Path) -> None:
        """A re-run of an unrecorded command writes no second start."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)
        first: bool = await session.record_slash_command_started(
            command_line="/compact", channel_message_id="row-1"
        )
        again: bool = await session.record_slash_command_started(
            command_line="/compact", channel_message_id="row-1"
        )

        resumed: SloAgentSession = _build_session(tmp_path=tmp_path, session_id=session.session_id)
        after_restart: bool = await resumed.record_slash_command_started(
            command_line="/compact", channel_message_id="row-1"
        )

        assert (first, again, after_restart) == (True, False, False)
        assert len(await _events_of_kind(session=resumed, kind="slash_command_started")) == 1

    @pytest.mark.asyncio
    async def test_a_start_does_not_count_as_a_record(self, tmp_path: Path) -> None:
        """The start and the record are separate idempotency scopes: the record still writes."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)
        await session.record_slash_command_started(command_line="/compact", channel_message_id="row-1")

        recorded: bool = await session.record_slash_command(
            command_line="/compact", result_text="ok", status="completed", channel_message_id="row-1"
        )

        assert recorded is True

    @pytest.mark.asyncio
    async def test_history_disabled_is_a_noop(self, tmp_path: Path) -> None:
        """Sessions without history skip the write."""
        session: SloAgentSession = SloAgentSession.build(
            config=SessionConfigDAO(workdir=tmp_path, enable_history=False)
        )

        assert await session.record_slash_command_started(command_line="/x", channel_message_id="r") is False

    @pytest.mark.asyncio
    async def test_never_reaches_model_context(self, tmp_path: Path) -> None:
        """A8: the projector skips the start."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)
        await session.record_slash_command_started(command_line="/compact", channel_message_id="row-1")
        assert session.history_store is not None
        events: list[SessionHistoryEventDAO] = await session.history_store.load_events(
            session_id=session.session_id
        )

        assert await SessionHistoryProjector.build_message_history(events=events) == []
        assert SessionHistoryProjector.context_events(events=events) == []


class TestRecordSettingsChanged:
    """113.a.2.7 §4: a settings change is one display-only event per request id."""

    _PREVIOUS: SessionSettingsDAO = SessionSettingsDAO(model_name="gpt-5.6-terra", reasoning_level="medium")
    _CURRENT: SessionSettingsDAO = SessionSettingsDAO(model_name="gpt-6-luna", reasoning_level="xhigh")

    @pytest.mark.asyncio
    async def test_writes_previous_and_current_settings(self, tmp_path: Path) -> None:
        """The metadata names both sides and the request id."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)

        persisted: bool = await session.record_settings_changed(
            previous=self._PREVIOUS, current=self._CURRENT, request_id="req-1"
        )

        assert persisted is True
        (event,) = await _events_of_kind(session=session, kind="session_settings_changed")
        assert event.turn_id is not None
        expected: dict[str, str] = {
            "previous_model_name": "gpt-5.6-terra",
            "previous_reasoning_level": "medium",
            "model_name": "gpt-6-luna",
            "reasoning_level": "xhigh",
            "request_id": "req-1",
        }
        assert {key: event.payload.metadata[key] for key in expected} == expected

    @pytest.mark.asyncio
    async def test_is_idempotent_on_request_id_also_after_a_restart(self, tmp_path: Path) -> None:
        """The same request id writes once, even through a resumed session."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)
        first: bool = await session.record_settings_changed(
            previous=self._PREVIOUS, current=self._CURRENT, request_id="req-1"
        )
        resumed: SloAgentSession = _build_session(tmp_path=tmp_path, session_id=session.session_id)
        again: bool = await resumed.record_settings_changed(
            previous=self._PREVIOUS, current=self._CURRENT, request_id="req-1"
        )

        assert (first, again) == (True, False)
        assert len(await _events_of_kind(session=resumed, kind="session_settings_changed")) == 1

    @pytest.mark.asyncio
    async def test_unchanged_settings_write_nothing(self, tmp_path: Path) -> None:
        """Equal previous and current is not a change."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)

        persisted: bool = await session.record_settings_changed(
            previous=self._PREVIOUS, current=self._PREVIOUS, request_id="req-1"
        )

        assert persisted is False
        assert await _events_of_kind(session=session, kind="session_settings_changed") == []

    @pytest.mark.asyncio
    async def test_never_reaches_model_context(self, tmp_path: Path) -> None:
        """A8: the projector skips the settings line."""
        session: SloAgentSession = _build_session(tmp_path=tmp_path)
        await session.record_settings_changed(
            previous=self._PREVIOUS, current=self._CURRENT, request_id="req-1"
        )
        assert session.history_store is not None
        events: list[SessionHistoryEventDAO] = await session.history_store.load_events(
            session_id=session.session_id
        )

        assert await SessionHistoryProjector.build_message_history(events=events) == []
        assert SessionHistoryProjector.context_events(events=events) == []
