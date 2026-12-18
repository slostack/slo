"""Spec 118.a.3 A6-A10: sidebar send delivery over the real SQLite queue and real history."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import asyncio
import sqlite3

import pytest
from langchain_core.messages import AIMessage

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO, SessionHistoryEventPayloadDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import ChannelMessageDAO, NewMessageDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.tui.channel.adapter import TuiChannelAdapter
from src.tui.sidebar.errors import SidebarDeliveryError
from tests.agents.slo_agent.channel_delivery.test_channel_poller import RecordingTurnRunner
from tests.agents.slo_agent.channel_delivery.test_session_channel_delivery import _build_session
from tests.tui.test_sidebar_discussion import SidebarWorld, answer, sidebar_world
from tests.tui.test_sidebar_send_to_parent import (
    RETRY_LABEL,
    button_labels,
    press_send_when_enabled,
    queue_rows,
    send_button,
    start_answered_sidebar,
    wait_can_ask,
)
from src.tui.workflows.session_progress_screen import SessionProgressScreen
from tests.tui.conftest import (
    _reset_event_renderer_overrides,
    _suppress_auth_modal,
)  # noqa: F401 - autouse TUI fixtures
from tests.tui.test_tui_channel_adapter_protocol import _AppStandIn, _session

PARENT_ID: str = "5f0c6a52-3d1e-4a57-9a3c-0d4f6e8b1c27"
SIDEBAR_ID: str = "0a2da5f7-bde9-4d7e-b791-6f7a3bf716e9"
TURN_ID: str = "7c1d2e3f-0000-4000-8000-000000000001"


async def _started_adapter(
    *, tmp_path: Path, session: Optional[SloAgentSession] = None
) -> tuple[TuiChannelAdapter, ChannelGateway]:
    """Return a started adapter over a real SQLite queue under ``tmp_path``."""
    repository: ChannelRepository = ChannelRepository(db_path=tmp_path / "channels.db")
    await repository.open()
    app: Any = _AppStandIn(session=session or _session(tmp_path=tmp_path))
    gateway: ChannelGateway = ChannelGateway(repository=repository)
    adapter: TuiChannelAdapter = TuiChannelAdapter(app=app, gateway=gateway)
    await adapter.start()
    parent_id: str = app._session.session_id if session else PARENT_ID
    await gateway.register_agent(
        session_id=channel_participant_id_for_session(session_id=parent_id), name="parent"
    )
    return adapter, gateway


async def test_sidebar_adapter_refuses_mismatched_stored_row_in_sqlite(tmp_path: Path) -> None:
    """Same id, one changed envelope field: ``id_conflict`` from send and lookup, row untouched."""
    adapter, gateway = await _started_adapter(tmp_path=tmp_path)
    try:
        message_id: UUID = uuid4()
        new: NewMessageDAO = adapter.build_sidebar_prompt(
            parent_session_id=PARENT_ID, message_id=message_id, text="Option 1."
        )
        stored = await adapter.send_sidebar_prompt(new=new)
        again = await adapter.send_sidebar_prompt(new=new)
        assert again.id == stored.id == message_id and again.message_index == stored.message_index
        shifted: datetime = new.sent_at.astimezone(timezone(timedelta(hours=5)))
        assert (
            await adapter.find_sidebar_prompt(new=new.model_copy(update={"sent_at": shifted}))
        ) is not None
        changes: list[dict[str, Any]] = [
            {"message_contents": "Option 2."},
            {"sender_id": uuid4()},
            {"recipient_id": uuid4()},
            {"channel_id": uuid4()},
            {"message_type": "note"},
            {"in_reply_to_id": uuid4()},
            {"force": True},
            {"coalesce_key": "k"},
            {"sent_at": new.sent_at + timedelta(seconds=1)},
        ]
        for change in changes:
            other: NewMessageDAO = new.model_copy(update=change)
            with pytest.raises(SidebarDeliveryError) as sent:
                await adapter.send_sidebar_prompt(new=other)
            with pytest.raises(SidebarDeliveryError) as found:
                await adapter.find_sidebar_prompt(new=other)
            assert sent.value.reason == found.value.reason == "id_conflict", change
        assert await adapter.find_sidebar_prompt(new=new) == stored
        pending = await gateway.list_pending_inbound_messages(recipient_id=stored.recipient_id)
        assert [row.id for row in pending] == [message_id]
        assert pending[0].message_contents == "Option 1."
    finally:
        await adapter.stop()


async def test_restart_distinguishes_uncommitted_unanchored_and_consumed_approvals(tmp_path: Path) -> None:
    """No row, an unanchored row, an anchored row and an accepted row each recover as the queue defines."""
    session = _build_session(tmp_path=tmp_path, responses=[AIMessage(content="unused")])
    adapter, gateway = await _started_adapter(tmp_path=tmp_path, session=session)
    runner: RecordingTurnRunner = RecordingTurnRunner()
    try:
        parent_id: str = session.session_id
        envelopes = [
            adapter.build_sidebar_prompt(parent_session_id=parent_id, message_id=uuid4(), text=f"answer {n}")
            for n in range(4)
        ]
        uncommitted, unanchored, anchored, consumed = envelopes
        for new in (unanchored, anchored, consumed):
            await adapter.send_sidebar_prompt(new=new)
        await gateway.accept(message_id=consumed.id)
        assert session.history_store is not None
        await session.history_store.ensure_session(session_id=parent_id, workdir=tmp_path, model_name=None)
        await session.history_store.append_event(
            event=SessionHistoryEventDAO(
                kind="user_message",
                session_id=parent_id,
                payload=SessionHistoryEventPayloadDAO(
                    content="answer 2", metadata={"channel_message_id": str(anchored.id)}
                ),
            )
        )
        poller = await session.start_channel_delivery(gateway=gateway, runner=runner, interval=0.02)
        await asyncio.sleep(0.15)
        assert poller.paused == "recovered" and runner.ran == []
        assert (await adapter.find_sidebar_prompt(new=uncommitted)) is None
        stored = {
            name: await adapter.find_sidebar_prompt(new=new)
            for name, new in (("unanchored", unanchored), ("anchored", anchored), ("consumed", consumed))
        }
        assert stored["unanchored"] is not None and stored["unanchored"].accepted_at is None
        assert stored["anchored"] is not None and stored["anchored"].accepted_at is not None
        assert stored["consumed"] is not None and stored["consumed"].accepted_at is not None
    finally:
        await session.stop_channel_delivery(reason="test_done")
        await adapter.stop()


class ScriptedGateway(ChannelGateway):
    """Real gateway that, once armed, misreports one ``send`` or ``find_message`` like a flaky disk."""

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Wrap a real repository; ``mode`` stays ``off`` until a test arms it."""
        super().__init__(repository=repository)
        self.mode: str = "off"
        self.find_fails: bool = False
        self.entered: asyncio.Event = asyncio.Event()
        self.hold: Optional[asyncio.Event] = None
        self.offered: list[NewMessageDAO] = []

    async def send(self, *, new: NewMessageDAO) -> ChannelMessageDAO:
        """Commit for real, then lose the acknowledgement, unless the mode says otherwise."""
        if self.hold is not None:
            self.entered.set()
            await self.hold.wait()
        self.offered.append(new)
        mode: str = self.mode
        self.mode = "off"
        if mode in {"missing", "expired"}:
            raise sqlite3.OperationalError("database is locked")
        stored: ChannelMessageDAO = await super().send(new=new)
        if mode == "accepted":
            await self.accept(message_id=new.id)
        if mode == "cancelled":
            await self.cancel(message_id=new.id)
        if mode in {"pending", "accepted", "cancelled", "lost_ack"}:
            raise sqlite3.OperationalError("acknowledgement lost")
        return stored

    async def find_message(self, *, message_id: UUID) -> Optional[ChannelMessageDAO]:
        """Fail the lookup when armed to, otherwise read the real row."""
        if self.find_fails:
            raise sqlite3.OperationalError("database is locked")
        return await super().find_message(message_id=message_id)


async def _answered_world_screen(*, world: SidebarWorld) -> SessionProgressScreen:
    """Open a sidebar, wait for its answer and for the send control to be live."""
    screen: SessionProgressScreen = await start_answered_sidebar(world=world)
    await wait_can_ask(world=world, screen=screen)
    return screen


async def test_lost_acknowledgement_of_committed_row_does_not_deliver_twice(tmp_path: Path) -> None:
    """A committed row whose acknowledgement is lost: one row, one anchor, one model delivery."""
    gateway: ScriptedGateway = ScriptedGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    parent = answer(content="parent ran once")
    async with sidebar_world(
        tmp_path=tmp_path, models=[answer(content="Lost ack text."), parent], channel_gateway=gateway
    ) as world:
        screen = await _answered_world_screen(world=world)
        gateway.mode = "lost_ack"
        await press_send_when_enabled(world=world, screen=screen)
        await world.wait(
            description="parent consumed the row",
            predicate=lambda: any(
                event.get("kind") == "user_message"
                for event in world.sidebar_events(sidebar_id=world.session.session_id)
            ),
        )
        await world.wait(description="turn settled", predicate=lambda: not world.session.is_running)
        (row,) = queue_rows(world=world)
        anchors = [
            event["payload"]["metadata"].get("channel_message_id")  # type: ignore[index]
            for event in world.sidebar_events(sidebar_id=world.session.session_id)
            if event.get("kind") == "user_message"
        ]
        assert anchors == [row[0]] and "Send not confirmed" not in world.notices()
        assert button_labels(screen=screen)[-1] != RETRY_LABEL


_OUTCOME_NOTICES: dict[str, str] = {
    "pending": "Queued for parent",
    "accepted": "Accepted by parent",
    "cancelled": "Send cancelled",
    "missing": "Send not confirmed",
    "lookup_failed": "Send not confirmed",
    "mismatch": "Send refused: message ID conflict",
    "expired": "Send not confirmed",
}


@pytest.mark.parametrize("outcome", list(_OUTCOME_NOTICES))
async def test_retry_reuses_the_same_envelope_only_when_unconfirmed(
    tmp_path: Path, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a missing row or an unreadable lookup (inside the retention window) offers Retry, unchanged."""
    gateway: ScriptedGateway = ScriptedGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    async with sidebar_world(
        tmp_path=tmp_path,
        models=[answer(content="Reviewed."), answer(content="unused")],
        channel_gateway=gateway,
    ) as world:
        await world.wait(description="poller", predicate=lambda: world.session.channel_poller is not None)
        world.session.channel_poller.pause(reason="test")  # type: ignore[union-attr]
        screen = await _answered_world_screen(world=world)
        if outcome == "mismatch":
            await _insert_conflicting_row(world=world, gateway=gateway, screen=screen)
        if outcome == "expired":
            monkeypatch.setattr("src.tui.sidebar.discussion.SIDEBAR_SEND_RETENTION", timedelta(0))
        gateway.mode = "missing" if outcome == "lookup_failed" else outcome
        gateway.find_fails = outcome == "lookup_failed"
        await press_send_when_enabled(world=world, screen=screen)
        await world.wait(
            description="outcome notice", predicate=lambda: _OUTCOME_NOTICES[outcome] in world.notices()
        )
        await world.pilot.pause()
        retry_offered: bool = (
            button_labels(screen=screen)[-1] == RETRY_LABEL and not send_button(screen=screen).disabled
        )
        assert retry_offered == (outcome in {"missing", "lookup_failed"})
        if not retry_offered:
            return
        gateway.find_fails = False
        await press_send_when_enabled(world=world, screen=screen)
        await world.wait(description="retry stored", predicate=lambda: len(queue_rows(world=world)) == 1)
        to_parent = [
            offered
            for offered in gateway.offered
            if offered.recipient_id == channel_participant_id_for_session(session_id=world.session.session_id)
        ]
        assert to_parent[-1] == to_parent[0]
        stored = await gateway.find_message(message_id=to_parent[0].id)
        assert stored is not None and stored.sent_at == to_parent[0].sent_at


async def _insert_conflicting_row(
    *, world: SidebarWorld, gateway: ScriptedGateway, screen: SessionProgressScreen
) -> None:
    """Store a different message under the id the approval will use."""
    adapter = world.app.channel_adapter
    assert adapter is not None and screen._snapshot is not None
    turn_id: str = str(screen._snapshot.sidebar_send_turn_id)
    expected: UUID = uuid5(
        NAMESPACE_URL, f"slo/sidebar/{world.session.session_id}/{screen.key.session_id}/{turn_id}"
    )
    await gateway.send(
        new=NewMessageDAO(
            id=expected,
            sender_id=adapter.user_participant.id,
            recipient_id=channel_participant_id_for_session(session_id=world.session.session_id),
            message_contents="a different message",
            channel_id=adapter.channel.id,
        )
    )


async def test_seal_joins_admitted_send_before_rebinding(tmp_path: Path) -> None:
    """Escape after an admitted send: the finalizer waits for it; the committed row stays, addressed to the parent."""
    gateway: ScriptedGateway = ScriptedGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    async with sidebar_world(
        tmp_path=tmp_path,
        models=[answer(content="Joined."), answer(content="parent ran")],
        channel_gateway=gateway,
    ) as world:
        await world.wait(description="poller", predicate=lambda: world.session.channel_poller is not None)
        world.session.channel_poller.pause(reason="test")  # type: ignore[union-attr]
        screen = await _answered_world_screen(world=world)
        gateway.hold = asyncio.Event()
        try:
            await press_send_when_enabled(world=world, screen=screen)
            await world.wait(description="send in flight", predicate=gateway.entered.is_set)
            await world.pilot.press("escape")
            await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
            owner = world.app._sidebar
            assert owner is not None and [row.status for row in owner.sidebar_rows()] == ["ending"]
            assert queue_rows(world=world) == []
        finally:
            gateway.hold.set()
        await world.wait(
            description="finalized after the send joined",
            predicate=lambda: all(row.status not in {"running", "ending"} for row in owner.sidebar_rows()),
        )
        (row,) = queue_rows(world=world)
        assert row[1].endswith("\n\nJoined.") and row[2] == 0
