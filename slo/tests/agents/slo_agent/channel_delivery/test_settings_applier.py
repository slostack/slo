"""Journey tests for the session settings applier (113.a.2.5 §10 A4, A6-A12).

Journey: the owner's poller publishes the session's settings as ``configured``
rows and applies ``configure`` rows (settings requests) in queue order against
a real ``SloAgentSession``.

Doubles policy: real ``channels.db`` under ``tmp_path``, real history root and
sessions built from ``SessionConfigDAO``; switching builds no agent and calls no
network. ``RecordingTurnRunner`` is a small real ``TurnRunner`` implementation
(an injected seam), not a patch of Slo internals.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Optional
from uuid import UUID, uuid4

import pytest

from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_store import CredentialStore

from src.agents.slo_agent.channel_delivery.poller import ChannelPoller
from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.agents.slo_agent.channel_delivery.settings_applier import SessionSettingsApplier
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import (
    ChannelDAO,
    ChannelMessageDAO,
    NewMessageDAO,
    ParticipantDAO,
    SessionSettingsChangeDAO,
    SessionSettingsDAO,
)
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository

_START_MODEL: str = "claude-sonnet-4-6"
_OTHER_MODEL: str = "claude-opus-4-8"
_OTHER_MODEL_ONLY_LEVEL: str = "xhigh"  # supported by claude-opus-4-8, not by claude-sonnet-4-6
_UNSIGNED_MODEL: str = "gpt-5.4"
_FAST_INTERVAL: float = 0.02


class RecordingTurnRunner:
    """Real ``TurnRunner`` that records the model each run starts on.

    Blocks every run until released when ``hold`` is set, so a test can queue
    rows while a turn is in flight.
    """

    def __init__(self, *, session: SloAgentSession, hold: Optional[asyncio.Event] = None) -> None:
        """Bind the runner to the session whose model it records."""
        self._session: SloAgentSession = session
        self._hold: Optional[asyncio.Event] = hold
        self.models_at_start: list[str] = []
        self.ran: list[UUID] = []

    async def run(
        self,
        *,
        message: ChannelMessageDAO,
        on_started: Callable[[], Awaitable[None]],
    ) -> TurnOutcomeDAO:
        """Record the model in force, accept the row, then finish normally."""
        self.models_at_start.append(self._session.active_model_name)
        self.ran.append(message.id)
        await on_started()
        if self._hold is not None and len(self.ran) == 1:
            await self._hold.wait()
        return TurnOutcomeDAO(status="completed", final_text="done")


class GatedPreparationSession(SloAgentSession):
    """Real session whose model preparation waits until the test releases it.

    Model preparation may await I/O in production (an OpenRouter route check,
    a bridge start); the gate makes that wait observable without patching.
    """

    preparation_started: asyncio.Event
    preparation_release: asyncio.Event

    async def prepare_model_selection(self, *, model_name: str) -> str:
        """Signal the start of preparation, wait for release, then prepare for real."""
        self.preparation_started.set()
        await self.preparation_release.wait()
        return await super().prepare_model_selection(model_name=model_name)


class ChangedButPreparingSession(SloAgentSession):
    """Expose the interval after model mutation but before command completion."""

    changed: asyncio.Event
    release: asyncio.Event

    async def prepare_model_selection(self, *, model_name: str) -> str:
        """Prepare for real, then let a competing publisher observe the new state."""
        result: str = await super().prepare_model_selection(model_name=model_name)
        self.changed.set()
        await self.release.wait()
        return result


class SettingsDesk:
    """A real gateway, a real session and a desktop-like requester for one test."""

    def __init__(
        self, *, gateway: ChannelGateway, tmp_path: Path, channel: ChannelDAO, user: ParticipantDAO
    ) -> None:
        """Keep the shared gateway and the requester identity."""
        self.gateway: ChannelGateway = gateway
        self.channel: ChannelDAO = channel
        self.user: ParticipantDAO = user
        self.session_id: UUID = uuid4()
        self._tmp_path: Path = tmp_path
        self.started: list[SloAgentSession] = []

    def build_session(
        self, *, model_name: str = _START_MODEL, session_type: type[SloAgentSession] = SloAgentSession
    ) -> SloAgentSession:
        """Build a real session for this desk's session id."""
        return session_type.build(
            config=SessionConfigDAO(
                workdir=self._tmp_path,
                model_name=model_name,
                history_root=self._tmp_path / "history",
                session_id=str(self.session_id),
            )
        )

    async def start_delivery(
        self,
        *,
        session: SloAgentSession,
        runner: RecordingTurnRunner,
        on_settings_changed: Optional[Callable[[], None]] = None,
    ) -> ChannelPoller:
        """Start the production wiring (applier included) on a fast interval."""
        self.started.append(session)
        return await session.start_channel_delivery(
            gateway=self.gateway,
            runner=runner,
            interval=_FAST_INTERVAL,
            on_settings_changed=on_settings_changed,
        )

    async def request(
        self, *, model_name: Optional[str] = None, reasoning_level: Optional[str] = None
    ) -> ChannelMessageDAO:
        """Send one settings request the way the desktop helper does."""
        change: SessionSettingsChangeDAO = SessionSettingsChangeDAO(
            model_name=model_name, reasoning_level=reasoning_level  # type: ignore[arg-type]
        )
        return await self.gateway.send(
            new=change.to_new_message(
                request_id=uuid4(),
                sender_id=self.user.id,
                recipient_id=self.session_id,
                channel_id=self.channel.id,
            )
        )

    async def prompt(self, *, text: str) -> ChannelMessageDAO:
        """Send one prompt row."""
        return await self.gateway.send(
            new=NewMessageDAO(
                sender_id=self.user.id,
                recipient_id=self.session_id,
                message_contents=text,
                channel_id=self.channel.id,
            )
        )

    async def rows(self) -> list[ChannelMessageDAO]:
        """Read the session's whole conversation in log order."""
        return await self.gateway.list_conversation_messages(agent_session_id=self.session_id)

    async def settings_records(self) -> list[ChannelMessageDAO]:
        """Read the ``configured`` rows in log order."""
        return [row for row in await self.rows() if row.message_type == "configured"]

    async def settings_lines(self, *, session: SloAgentSession) -> list[SessionHistoryEventDAO]:
        """Read the ``session_settings_changed`` history events of ``session`` in append order."""
        assert session.history_store is not None
        events: list[SessionHistoryEventDAO] = await session.history_store.load_events(
            session_id=session.session_id
        )
        return [event for event in events if event.kind == "session_settings_changed"]

    async def row(self, *, message_id: UUID) -> ChannelMessageDAO:
        """Read one row back from the database."""
        found: Optional[ChannelMessageDAO] = await self.gateway.find_message(message_id=message_id)
        assert found is not None
        return found


@pytest.fixture(autouse=True)
def _signed_in_anthropic_only() -> None:
    """Sign in Anthropic through the real credential store; OpenAI stays signed out."""
    CredentialStore().persist(
        cred=CredentialDAO(
            provider=ProviderName.ANTHROPIC, auth_type=AuthType.API_KEY, access_token="test-anthropic-key"
        )
    )


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[SettingsDesk]:
    """A fresh channels.db with one desktop-like requester."""
    repository: ChannelRepository = ChannelRepository(db_path=tmp_path / "channels.db")
    await repository.open()
    gateway: ChannelGateway = ChannelGateway(repository=repository)
    channel: ChannelDAO = await gateway.register_channel(kind="tui", name="desktop@testhost")
    user: ParticipantDAO = await gateway.register_user(channel_id=channel.id, name="desktop user")
    settings_desk: SettingsDesk = SettingsDesk(gateway=gateway, tmp_path=tmp_path, channel=channel, user=user)
    yield settings_desk
    for session in settings_desk.started:
        if session.channel_poller is not None:
            await session.stop_channel_delivery(reason="test_done")
    await gateway.close()


async def _wait_until(*, predicate: Callable[[], Awaitable[bool]], timeout_seconds: float = 10.0) -> None:
    """Poll an async predicate until it holds or the timeout expires."""
    async with asyncio.timeout(timeout_seconds):
        while not await predicate():
            await asyncio.sleep(0.01)


async def _settle_ticks() -> None:
    """Let the fast poller run many ticks."""
    await asyncio.sleep(_FAST_INTERVAL * 15)


class TestSettingsRecords:
    async def test_records_start_and_owner_changes(self, desk: SettingsDesk) -> None:
        """A4: WHEN delivery starts and then the owner changes the model THEN one record per distinct state, none on idle ticks."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))

        records: list[ChannelMessageDAO] = await desk.settings_records()
        assert [SessionSettingsDAO.from_message(message=r).model_name for r in records] == [_START_MODEL]
        assert records[0].in_reply_to_id is None

        await _settle_ticks()
        assert len(await desk.settings_records()) == 1

        outcome: str = await session.prepare_model_selection(model_name=_OTHER_MODEL)
        assert session.active_model_name == _OTHER_MODEL, outcome

        async def _two_records() -> bool:
            return len(await desk.settings_records()) == 2

        await _wait_until(predicate=_two_records)
        await _settle_ticks()
        latest: Optional[SessionSettingsDAO] = await desk.gateway.latest_session_settings(
            session_id=desk.session_id
        )
        assert latest is not None and latest.model_name == _OTHER_MODEL
        assert len(await desk.settings_records()) == 2


class TestSettingsRequests:
    async def test_idle_request_applies(self, desk: SettingsDesk) -> None:
        """A6: WHEN an idle session gets a request for another signed-in model THEN it applies and the record answers it."""
        session: SloAgentSession = desk.build_session()
        notified: list[str] = []
        notification_received = asyncio.Event()

        def on_settings_changed() -> None:
            """Record the actual callback, which follows settlement and history I/O."""
            notified.append(session.active_model_name)
            notification_received.set()

        await desk.start_delivery(
            session=session,
            runner=RecordingTurnRunner(session=session),
            on_settings_changed=on_settings_changed,
        )

        request: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)

        async def _accepted() -> bool:
            return (await desk.row(message_id=request.id)).accepted_at is not None

        await _wait_until(predicate=_accepted)
        assert session.active_model_name == _OTHER_MODEL
        records: list[ChannelMessageDAO] = await desk.settings_records()
        assert records[-1].in_reply_to_id == request.id
        assert SessionSettingsDAO.from_message(message=records[-1]).model_name == _OTHER_MODEL
        await asyncio.wait_for(notification_received.wait(), timeout=15.0)
        assert len(await desk.settings_records()) == 2, "start record plus the one answering the request"
        assert notified == [_OTHER_MODEL]

    async def test_request_applies_in_log_order(self, desk: SettingsDesk) -> None:
        """A7: WHEN prompt A runs, B is queued, then a request arrives THEN B runs on the old model and the request applies after B."""
        session: SloAgentSession = desk.build_session()
        hold: asyncio.Event = asyncio.Event()
        runner: RecordingTurnRunner = RecordingTurnRunner(session=session, hold=hold)
        await desk.start_delivery(session=session, runner=runner)

        prompt_a: ChannelMessageDAO = await desk.prompt(text="A")

        async def _a_running() -> bool:
            return len(runner.ran) == 1

        await _wait_until(predicate=_a_running)
        prompt_b: ChannelMessageDAO = await desk.prompt(text="B")
        request: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)
        hold.set()

        async def _request_accepted() -> bool:
            return (await desk.row(message_id=request.id)).accepted_at is not None

        await _wait_until(predicate=_request_accepted)
        assert runner.ran == [prompt_a.id, prompt_b.id]
        assert runner.models_at_start == [_START_MODEL, _START_MODEL]
        assert session.active_model_name == _OTHER_MODEL
        b_reply: Optional[ChannelMessageDAO] = await desk.gateway.find_reply(message_id=prompt_b.id)
        record: ChannelMessageDAO = (await desk.settings_records())[-1]
        assert b_reply is not None and b_reply.message_index < record.message_index

    async def test_newer_request_supersedes(self, desk: SettingsDesk) -> None:
        """A8: WHEN requests X then Y arrive during a turn THEN X is superseded and only Y applies, with one record."""
        session: SloAgentSession = desk.build_session()
        hold: asyncio.Event = asyncio.Event()
        runner: RecordingTurnRunner = RecordingTurnRunner(session=session, hold=hold)
        await desk.start_delivery(session=session, runner=runner)
        await desk.prompt(text="A")

        async def _a_running() -> bool:
            return len(runner.ran) == 1

        await _wait_until(predicate=_a_running)
        request_x: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)
        request_y: ChannelMessageDAO = await desk.request(reasoning_level="low")
        hold.set()

        async def _y_accepted() -> bool:
            return (await desk.row(message_id=request_y.id)).accepted_at is not None

        await _wait_until(predicate=_y_accepted)
        stored_x: ChannelMessageDAO = await desk.row(message_id=request_x.id)
        assert stored_x.cancel_reason == "superseded"
        assert session.active_model_name == _START_MODEL
        assert session.active_reasoning_level == "low"
        records_answering_requests: list[ChannelMessageDAO] = [
            r for r in await desk.settings_records() if r.in_reply_to_id is not None
        ]
        assert [r.in_reply_to_id for r in records_answering_requests] == [request_y.id]

    async def test_refused_model_keeps_settings(self, desk: SettingsDesk) -> None:
        """A9: WHEN the requested model has no credential THEN the request is refused with Slo's message and nothing changes."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))
        records_before: int = len(await desk.settings_records())

        request: ChannelMessageDAO = await desk.request(model_name=_UNSIGNED_MODEL)

        async def _refused() -> bool:
            return (await desk.row(message_id=request.id)).cancel_reason == "refused"

        await _wait_until(predicate=_refused)
        reply: Optional[ChannelMessageDAO] = await desk.gateway.find_reply(message_id=request.id)
        assert reply is not None and reply.message_contents.strip()
        assert session.active_model_name == _START_MODEL
        await _settle_ticks()
        assert len(await desk.settings_records()) == records_before

    async def test_unsupported_level_refused(self, desk: SettingsDesk) -> None:
        """A10: WHEN the request names a level the model lacks THEN it is refused and the level is unchanged."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))
        level_before = session.active_reasoning_level

        request: ChannelMessageDAO = await desk.request(reasoning_level=_OTHER_MODEL_ONLY_LEVEL)

        async def _refused() -> bool:
            return (await desk.row(message_id=request.id)).cancel_reason == "refused"

        await _wait_until(predicate=_refused)
        reply: Optional[ChannelMessageDAO] = await desk.gateway.find_reply(message_id=request.id)
        assert reply is not None
        assert reply.message_contents == f"{_OTHER_MODEL_ONLY_LEVEL} is not supported by {_START_MODEL}."
        assert session.active_reasoning_level == level_before

    async def test_refusal_to_a_closed_requester_still_settles_the_request(self, desk: SettingsDesk) -> None:
        """WHEN the requester closed before the refusal THEN the request is cancelled as refused once, not retried every tick."""
        session: SloAgentSession = desk.build_session()
        poller: ChannelPoller = await desk.start_delivery(
            session=session, runner=RecordingTurnRunner(session=session)
        )
        poller.pause(reason="test")
        requester_id: UUID = uuid4()
        await desk.gateway.register_agent(session_id=requester_id, name="requesting agent")
        request: ChannelMessageDAO = await desk.gateway.send(
            new=SessionSettingsChangeDAO(model_name=_UNSIGNED_MODEL).to_new_message(
                request_id=uuid4(),
                sender_id=requester_id,
                recipient_id=desk.session_id,
                channel_id=desk.channel.id,
            )
        )
        await desk.gateway.close_agent(session_id=requester_id, reason="session_closed")
        poller.resume()

        async def _settled() -> bool:
            return (await desk.row(message_id=request.id)).cancelled_at is not None

        await _wait_until(predicate=_settled)
        assert (await desk.row(message_id=request.id)).cancel_reason == "refused"
        assert await desk.gateway.find_reply(message_id=request.id) is None

    async def test_unreadable_request_is_refused(self, desk: SettingsDesk) -> None:
        """WHEN a configure row's body cannot be read THEN it is refused with the unreadable message."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))
        garbled: ChannelMessageDAO = await desk.gateway.send(
            new=NewMessageDAO(
                sender_id=desk.user.id,
                recipient_id=desk.session_id,
                message_contents="not json",
                message_type="configure",
                channel_id=desk.channel.id,
            )
        )

        async def _refused() -> bool:
            return (await desk.row(message_id=garbled.id)).cancel_reason == "refused"

        await _wait_until(predicate=_refused)
        reply: Optional[ChannelMessageDAO] = await desk.gateway.find_reply(message_id=garbled.id)
        assert reply is not None and reply.message_contents == "This settings request could not be read."


class TestSettingsRequestLifecycle:
    async def test_close_cancels_and_lease_loss_keeps(self, desk: SettingsDesk) -> None:
        """A11: WHEN the owner closes with a pending request THEN it is cancelled; WHEN the lease is lost it stays pending."""
        session: SloAgentSession = desk.build_session()
        poller: ChannelPoller = await desk.start_delivery(
            session=session, runner=RecordingTurnRunner(session=session)
        )
        poller.pause(reason="test")
        closing_request: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)
        await session.stop_channel_delivery(reason="session_closed")
        closed: ChannelMessageDAO = await desk.row(message_id=closing_request.id)
        assert closed.cancelled_at is not None and closed.cancel_reason == "session_closed"

        next_session: SloAgentSession = desk.build_session()
        next_poller: ChannelPoller = await desk.start_delivery(
            session=next_session, runner=RecordingTurnRunner(session=next_session)
        )
        next_poller.pause(reason="test")
        kept_request: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)
        await next_session.stop_channel_delivery(reason="lease_lost", close_participant=False)
        kept: ChannelMessageDAO = await desk.row(message_id=kept_request.id)
        assert kept.accepted_at is None and kept.cancelled_at is None

    async def test_pending_request_survives_restart(self, desk: SettingsDesk) -> None:
        """A12: WHEN an owner stops before applying a request THEN a new owner applies it exactly once."""
        first: SloAgentSession = desk.build_session()
        first_poller: ChannelPoller = await desk.start_delivery(
            session=first, runner=RecordingTurnRunner(session=first)
        )
        first_poller.pause(reason="test")
        request: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)
        await first.stop_channel_delivery(reason="lease_lost", close_participant=False)
        assert (await desk.row(message_id=request.id)).accepted_at is None

        second: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=second, runner=RecordingTurnRunner(session=second))

        async def _accepted() -> bool:
            return (await desk.row(message_id=request.id)).accepted_at is not None

        await _wait_until(predicate=_accepted)
        await _settle_ticks()
        assert second.active_model_name == _OTHER_MODEL
        answering: list[ChannelMessageDAO] = [
            r for r in await desk.settings_records() if r.in_reply_to_id == request.id
        ]
        assert len(answering) == 1


class TestSettingsRequestRaces:
    async def test_queue_listing_does_not_wait_for_model_preparation(self, desk: SettingsDesk) -> None:
        """WHEN a request is being applied THEN the queue still lists, and the next prompt runs on the new model."""
        session: SloAgentSession = desk.build_session(session_type=GatedPreparationSession)
        assert isinstance(session, GatedPreparationSession)
        session.preparation_started = asyncio.Event()
        session.preparation_release = asyncio.Event()
        runner: RecordingTurnRunner = RecordingTurnRunner(session=session)
        poller: ChannelPoller = await desk.start_delivery(session=session, runner=runner)

        request: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)
        await asyncio.wait_for(session.preparation_started.wait(), timeout=10.0)
        queued: ChannelMessageDAO = await desk.prompt(text="after the switch")
        listed: list[ChannelMessageDAO] = await asyncio.wait_for(poller.pending_prompts(), timeout=2.0)
        assert [row.id for row in listed] == [queued.id]
        session.preparation_release.set()

        async def _queued_ran() -> bool:
            return runner.ran == [queued.id]

        await _wait_until(predicate=_queued_ran)
        assert runner.models_at_start == [_OTHER_MODEL]
        assert (await desk.row(message_id=request.id)).accepted_at is not None

    async def test_request_settled_elsewhere_still_publishes_the_change(self, desk: SettingsDesk) -> None:
        """WHEN a request is superseded while the session prepares it THEN the applied model is still recorded."""
        session: SloAgentSession = desk.build_session()
        await desk.gateway.register_agent(session_id=desk.session_id, name="slo settings", durable_inbox=True)
        applier: SessionSettingsApplier = SessionSettingsApplier(
            gateway=desk.gateway, session=session, participant_id=desk.session_id
        )
        await applier.record_if_changed()
        stale_request: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)
        await desk.request(reasoning_level="low")

        await applier.apply(request=stale_request)
        await applier.record_if_changed()

        assert session.active_model_name == _OTHER_MODEL
        assert (await desk.row(message_id=stale_request.id)).cancel_reason == "superseded"
        latest: Optional[SessionSettingsDAO] = await desk.gateway.latest_session_settings(
            session_id=desk.session_id
        )
        assert latest is not None and latest.model_name == _OTHER_MODEL


class TestSettingsLine:
    """113.a.2.7 §4 / A3, A4: an applied change writes one settings line in history."""

    async def test_start_record_writes_no_line(self, desk: SettingsDesk) -> None:
        """No previous value at poller start: no line, and idle ticks add none."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))
        await _settle_ticks()

        assert await desk.settings_lines(session=session) == []

    async def test_applied_request_writes_one_line_keyed_by_the_request(self, desk: SettingsDesk) -> None:
        """A model + reasoning request yields one line with both sides and the request id."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))
        previous_level: str = session.active_reasoning_level
        request: ChannelMessageDAO = await desk.request(
            model_name=_OTHER_MODEL, reasoning_level=_OTHER_MODEL_ONLY_LEVEL
        )

        async def _accepted() -> bool:
            return (await desk.row(message_id=request.id)).accepted_at is not None

        await _wait_until(predicate=_accepted)
        await _settle_ticks()

        (line,) = await desk.settings_lines(session=session)
        metadata: dict[str, object] = line.payload.metadata
        assert metadata["request_id"] == str(request.id)
        assert (metadata["previous_model_name"], metadata["previous_reasoning_level"]) == (
            _START_MODEL,
            previous_level,
        )
        assert (metadata["model_name"], metadata["reasoning_level"]) == (
            _OTHER_MODEL,
            _OTHER_MODEL_ONLY_LEVEL,
        )

    async def test_request_that_changes_nothing_writes_no_line(self, desk: SettingsDesk) -> None:
        """Asking for the model already in force is accepted but not a change."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))
        request: ChannelMessageDAO = await desk.request(model_name=_START_MODEL)

        async def _accepted() -> bool:
            return (await desk.row(message_id=request.id)).accepted_at is not None

        await _wait_until(predicate=_accepted)
        await _settle_ticks()

        assert await desk.settings_lines(session=session) == []

    async def test_owner_change_writes_one_line_with_a_fresh_id(self, desk: SettingsDesk) -> None:
        """A keyboard change in the owner (no request row) is published once, with a uuid key."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))
        await session.prepare_model_selection(model_name=_OTHER_MODEL)

        async def _line_written() -> bool:
            return len(await desk.settings_lines(session=session)) == 1

        await _wait_until(predicate=_line_written)
        await _settle_ticks()

        (line,) = await desk.settings_lines(session=session)
        assert UUID(str(line.payload.metadata["request_id"]))
        assert line.payload.metadata["model_name"] == _OTHER_MODEL

    async def test_refused_request_writes_no_line(self, desk: SettingsDesk) -> None:
        """A refused request changes nothing, so it leaves no line."""
        session: SloAgentSession = desk.build_session()
        await desk.start_delivery(session=session, runner=RecordingTurnRunner(session=session))
        request: ChannelMessageDAO = await desk.request(model_name=_UNSIGNED_MODEL)

        async def _settled() -> bool:
            return (await desk.row(message_id=request.id)).accepted_at is not None or (
                await desk.row(message_id=request.id)
            ).cancelled_at is not None

        await _wait_until(predicate=_settled)
        await _settle_ticks()

        assert await desk.settings_lines(session=session) == []

    async def test_model_command_writes_a_line_keyed_by_the_command_row(self, desk: SettingsDesk) -> None:
        """A4: ``/model x`` from the composer is published with the command row's id."""
        session: SloAgentSession = desk.build_session()
        session_poller: ChannelPoller = await session.start_channel_delivery(
            gateway=desk.gateway,
            runner=RecordingTurnRunner(session=session),
            interval=_FAST_INTERVAL,
            handle_slash_commands=True,
        )
        desk.started.append(session)
        assert session_poller is not None
        command: ChannelMessageDAO = await desk.prompt(text=f"/model {_OTHER_MODEL}")

        async def _line_written() -> bool:
            return len(await desk.settings_lines(session=session)) == 1

        await _wait_until(predicate=_line_written)

        (line,) = await desk.settings_lines(session=session)
        assert line.payload.metadata["request_id"] == str(command.id)
        assert line.payload.metadata["previous_model_name"] == _START_MODEL
        assert line.payload.metadata["model_name"] == _OTHER_MODEL

    async def test_tick_during_a_model_command_leaves_the_line_to_the_command(
        self, desk: SettingsDesk
    ) -> None:
        """A4: live poller ticks during model preparation never claim the command's change."""
        session: SloAgentSession = desk.build_session(session_type=ChangedButPreparingSession)
        assert isinstance(session, ChangedButPreparingSession)
        session.changed = asyncio.Event()
        session.release = asyncio.Event()
        await session.start_channel_delivery(
            gateway=desk.gateway,
            runner=RecordingTurnRunner(session=session),
            interval=_FAST_INTERVAL,
            handle_slash_commands=True,
        )
        desk.started.append(session)
        command: ChannelMessageDAO = await desk.prompt(text=f"/model {_OTHER_MODEL}")

        try:
            await asyncio.wait_for(session.changed.wait(), timeout=10.0)
            await _settle_ticks()
            assert await desk.settings_lines(session=session) == []
        finally:
            session.release.set()

        async def _line_written() -> bool:
            return len(await desk.settings_lines(session=session)) == 1

        await _wait_until(predicate=_line_written)
        await _settle_ticks()

        (line,) = await desk.settings_lines(session=session)
        assert line.payload.metadata["request_id"] == str(command.id)
        assert line.payload.metadata["previous_model_name"] == _START_MODEL
        assert line.payload.metadata["model_name"] == _OTHER_MODEL

    @pytest.mark.parametrize("cancel_command", [False, True])
    async def test_command_identity_survives_publication_during_model_preparation(
        self, desk: SettingsDesk, cancel_command: bool
    ) -> None:
        """A tick racing a model command must preserve the command's history identity."""
        from src.agents.slo_agent.channel_delivery.command_runner import ChannelCommandRunner
        from src.agents.slo_agent.channel_delivery.boundary_inbox import ChannelBoundaryInbox
        from src.tui.editor_launcher import EditorLauncher

        session: SloAgentSession = desk.build_session(session_type=ChangedButPreparingSession)
        assert isinstance(session, ChangedButPreparingSession)
        session.changed = asyncio.Event()
        session.release = asyncio.Event()
        await desk.gateway.register_agent(session_id=desk.session_id, name="slo test")
        poller: ChannelPoller = ChannelPoller(
            gateway=desk.gateway,
            session=session,
            runner=RecordingTurnRunner(session=session),
            replies=ReplyWriter(gateway=desk.gateway),
            boundary_inbox=ChannelBoundaryInbox(gateway=desk.gateway, agent_id=desk.session_id),
        )
        applier: SessionSettingsApplier = SessionSettingsApplier(
            gateway=desk.gateway, session=session, participant_id=desk.session_id
        )
        await applier.record_if_changed()
        runner: ChannelCommandRunner = ChannelCommandRunner(
            session=session,
            gateway=desk.gateway,
            poller_controls=poller,
            editor_launcher=EditorLauncher(),
            settings_applier=applier,
        )
        command: ChannelMessageDAO = await desk.prompt(text=f"/model {_OTHER_MODEL}")
        command_task: asyncio.Task[TurnOutcomeDAO] = asyncio.create_task(runner.run(row=command))
        try:
            async with asyncio.timeout(10):
                await session.changed.wait()
                # A tick must return while preparation is held, without stealing attribution.
                await applier.record_if_changed()
                if cancel_command:
                    command_task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await command_task
                else:
                    session.release.set()
                    await command_task
                await applier.record_if_changed()
            (line,) = await desk.settings_lines(session=session)
            assert line.payload.metadata["request_id"] == str(command.id)
            assert line.payload.metadata["previous_model_name"] == _START_MODEL
            assert line.payload.metadata["model_name"] == _OTHER_MODEL
        finally:
            session.release.set()
            await asyncio.gather(command_task, return_exceptions=True)

    async def test_two_publishers_of_one_change_write_one_record_and_one_line(
        self, desk: SettingsDesk
    ) -> None:
        """A ``/model`` command and a poller tick that meet the same change publish it once."""
        session: SloAgentSession = desk.build_session()
        await desk.gateway.register_agent(session_id=desk.session_id, name="slo test")
        applier: SessionSettingsApplier = SessionSettingsApplier(
            gateway=desk.gateway, session=session, participant_id=desk.session_id
        )
        await applier.record_if_changed()
        await session.prepare_model_selection(model_name=_OTHER_MODEL)

        await asyncio.gather(
            applier.record_if_changed(change_request_id="command-row"), applier.record_if_changed()
        )

        assert len(await desk.settings_records()) == 2
        (line,) = await desk.settings_lines(session=session)
        assert line.payload.metadata["request_id"] == "command-row"


class InterruptedSettingsGateway(ChannelGateway):
    """Inject pre-commit failure or a publication barrier around real SQLite writes."""

    failure: bool = False
    hold: bool = False
    hold_after_commit: bool = False

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Keep the real repository and deterministic publication barriers."""
        super().__init__(repository=repository)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def record_session_settings(
        self, *, session_id: UUID, settings: SessionSettingsDAO
    ) -> ChannelMessageDAO:
        """Fail before commit, or wait before delegating to the real gateway."""
        if self.failure:
            raise OSError("test publication unavailable")
        if self.hold:
            self.entered.set()
            await self.release.wait()
        result = await super().record_session_settings(session_id=session_id, settings=settings)
        if self.hold_after_commit:
            self.entered.set()
            await self.release.wait()
        return result


class TestPublicationOwnership:
    """Pending command admission and retained publication through real storage."""

    @pytest.mark.parametrize("cancel_waiter", [False, True])
    async def test_tick_does_not_queue_behind_pending_command(
        self, desk: SettingsDesk, tmp_path: Path, cancel_waiter: bool
    ) -> None:
        """A tick returns while an ordinary publisher and a waiting command are held."""
        repository = ChannelRepository(db_path=tmp_path / "channels.db")
        await repository.open()
        gateway = InterruptedSettingsGateway(repository=repository)
        session = desk.build_session()
        await gateway.register_agent(session_id=desk.session_id, name="test")
        applier = SessionSettingsApplier(gateway=gateway, session=session, participant_id=desk.session_id)
        gateway.hold = True
        publisher = asyncio.create_task(applier.record_if_changed())
        admitted = asyncio.Event()
        release_command = asyncio.Event()
        waiting = asyncio.Event()

        async def command() -> None:
            """Announce the call before entering the command admission boundary."""
            waiting.set()
            async with applier.command_change(request_id="waiting-command"):
                admitted.set()
                await release_command.wait()

        task: Optional[asyncio.Task[None]] = None
        try:
            await asyncio.wait_for(gateway.entered.wait(), timeout=2)
            task = asyncio.create_task(command())
            await asyncio.wait_for(waiting.wait(), timeout=2)
            await asyncio.wait_for(applier.record_if_changed(), timeout=0.5)
            if cancel_waiter:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            gateway.release.set()
            await asyncio.wait_for(publisher, timeout=2)
            if not cancel_waiter:
                await asyncio.wait_for(admitted.wait(), timeout=2)
                await asyncio.wait_for(applier.record_if_changed(), timeout=0.5)
            release_command.set()
            await asyncio.gather(task, return_exceptions=True)
            await session.prepare_model_selection(model_name=_OTHER_MODEL)
            await applier.record_if_changed()
            assert len(await desk.settings_lines(session=session)) == 1
        finally:
            gateway.release.set()
            release_command.set()
            if task is not None:
                task.cancel()
            await asyncio.gather(publisher, *([task] if task else []), return_exceptions=True)
            await gateway.close()

    @pytest.mark.parametrize("cancel_publication", [False, True])
    @pytest.mark.parametrize("next_command", [False, True])
    async def test_failed_publication_retains_identity_and_snapshot(
        self, desk: SettingsDesk, tmp_path: Path, cancel_publication: bool, next_command: bool
    ) -> None:
        """A retry keeps the first command's identity even when another command arrives."""
        repository = ChannelRepository(db_path=tmp_path / "channels.db")
        await repository.open()
        gateway = InterruptedSettingsGateway(repository=repository)
        session = desk.build_session()
        await gateway.register_agent(session_id=desk.session_id, name="test")
        applier = SessionSettingsApplier(gateway=gateway, session=session, participant_id=desk.session_id)
        await applier.record_if_changed()
        first = await desk.prompt(text=f"/model {_OTHER_MODEL}")
        second = await desk.prompt(text=f"/model {_START_MODEL}")
        gateway.failure = not cancel_publication
        gateway.hold = cancel_publication

        async def command() -> None:
            """Mutate through the same admission boundary as the command runner."""
            async with applier.command_change(request_id=str(first.id)):
                await session.prepare_model_selection(model_name=_OTHER_MODEL)

        task = asyncio.create_task(command())
        try:
            if cancel_publication:
                await asyncio.wait_for(gateway.entered.wait(), timeout=2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await asyncio.wait_for(task, timeout=2)
            gateway.failure = False
            gateway.release.set()
            if next_command:
                async with applier.command_change(request_id=str(second.id)):
                    await session.prepare_model_selection(model_name=_START_MODEL)
            await applier.record_if_changed()
            lines = await desk.settings_lines(session=session)
            assert [line.payload.metadata["request_id"] for line in lines] == (
                [str(first.id), str(second.id)] if next_command else [str(first.id)]
            )
            assert lines[0].payload.metadata["previous_model_name"] == _START_MODEL
            assert lines[0].payload.metadata["model_name"] == _OTHER_MODEL
            assert len(await desk.settings_records()) == (3 if next_command else 2)
        finally:
            gateway.release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await gateway.close()

    async def test_pending_model_allows_real_poller_abort_before_preparation_returns(
        self, desk: SettingsDesk, tmp_path: Path
    ) -> None:
        """Queued admission cannot freeze a real poller's immediate abort reply."""
        from contextlib import asynccontextmanager
        from src.agents.slo_agent.channel_delivery.boundary_inbox import ChannelBoundaryInbox
        from src.agents.slo_agent.channel_delivery.command_runner import ChannelCommandRunner
        from src.tui.editor_launcher import EditorLauncher

        waiting = asyncio.Event()

        class AnnouncingApplier(SessionSettingsApplier):
            """Expose arrival at the supported command admission boundary."""

            @asynccontextmanager
            async def command_change(self, *, request_id: str) -> AsyncIterator[None]:
                """Signal before delegating without suspending between signal and admission."""
                waiting.set()
                async with super().command_change(request_id=request_id):
                    yield

        repository = ChannelRepository(db_path=tmp_path / "channels.db")
        await repository.open()
        gateway = InterruptedSettingsGateway(repository=repository)
        session = desk.build_session(session_type=GatedPreparationSession)
        assert isinstance(session, GatedPreparationSession)
        session.preparation_started = asyncio.Event()
        session.preparation_release = asyncio.Event()
        applier = AnnouncingApplier(gateway=gateway, session=session, participant_id=desk.session_id)
        poller = ChannelPoller(
            gateway=gateway,
            session=session,
            runner=RecordingTurnRunner(session=session),
            replies=ReplyWriter(gateway=gateway),
            settings_applier=applier,
            boundary_inbox=ChannelBoundaryInbox(gateway=gateway, agent_id=desk.session_id),
            interval=_FAST_INTERVAL,
        )
        poller.attach_command_runner(
            command_runner=ChannelCommandRunner(
                session=session,
                gateway=gateway,
                poller_controls=poller,
                editor_launcher=EditorLauncher(),
                settings_applier=applier,
            )
        )
        await poller.start()
        session.apply_reasoning_level(reasoning_level="low")
        gateway.hold = True
        publisher = asyncio.create_task(applier.record_if_changed())
        # Fair bounds: each step below writes SQLite rows and fsynced history, which took
        # over 1 s on the loaded CI runner. "Immediate" is proved by the reply arriving while
        # preparation is still gated (asserted below), not by the wall-clock cap: a frozen
        # reply never arrives, because the gate opens only in ``finally``.
        fair_wait_seconds: float = 10.0
        try:
            await asyncio.wait_for(gateway.entered.wait(), timeout=fair_wait_seconds)
            await desk.prompt(text=f"/model {_OTHER_MODEL}")
            await asyncio.wait_for(waiting.wait(), timeout=fair_wait_seconds)
            await asyncio.wait_for(applier.record_if_changed(), timeout=0.5)
            gateway.release.set()
            await asyncio.wait_for(publisher, timeout=fair_wait_seconds)
            await asyncio.wait_for(session.preparation_started.wait(), timeout=fair_wait_seconds)
            abort = await desk.prompt(text="/abort")

            async def abort_replied() -> bool:
                """Observe the durable reply, not merely task admission."""
                return any(row.in_reply_to_id == abort.id for row in await desk.rows())

            await _wait_until(predicate=abort_replied, timeout_seconds=fair_wait_seconds)
            assert not session.preparation_release.is_set()
        finally:
            gateway.release.set()
            session.preparation_release.set()
            await asyncio.wait_for(publisher, timeout=fair_wait_seconds)
            await asyncio.wait_for(poller.stop(reason="test_done"), timeout=fair_wait_seconds)
            await gateway.close()

    async def test_next_command_is_refused_until_pending_write_recovers(
        self, desk: SettingsDesk, tmp_path: Path
    ) -> None:
        """A persistent storage fault cannot overwrite a retained earlier snapshot."""
        repository = ChannelRepository(db_path=tmp_path / "channels.db")
        await repository.open()
        gateway = InterruptedSettingsGateway(repository=repository)
        session = desk.build_session()
        await gateway.register_agent(session_id=desk.session_id, name="test")
        applier = SessionSettingsApplier(gateway=gateway, session=session, participant_id=desk.session_id)
        try:
            await applier.record_if_changed()
            gateway.failure = True
            async with applier.command_change(request_id="first"):
                await session.prepare_model_selection(model_name=_OTHER_MODEL)
            with pytest.raises(OSError, match="publication unavailable"):
                async with applier.command_change(request_id="second"):
                    pytest.fail("second command must not mutate")
            gateway.failure = False
            await applier.record_if_changed()
            (line,) = await desk.settings_lines(session=session)
            assert line.payload.metadata["request_id"] == "first"
            assert len(await desk.settings_records()) == 2
        finally:
            await gateway.close()

    async def test_cancelled_committed_publication_retries_history_without_duplicate_row(
        self, desk: SettingsDesk, tmp_path: Path
    ) -> None:
        """Cancellation after SQLite commit retains attribution without reinserting settings."""
        repository = ChannelRepository(db_path=tmp_path / "channels.db")
        await repository.open()
        gateway = InterruptedSettingsGateway(repository=repository)
        session = desk.build_session()
        await gateway.register_agent(session_id=desk.session_id, name="test")
        applier = SessionSettingsApplier(gateway=gateway, session=session, participant_id=desk.session_id)
        await applier.record_if_changed()
        gateway.hold_after_commit = True

        async def command() -> None:
            """Change settings with attributed ownership."""
            async with applier.command_change(request_id="committed-command"):
                await session.prepare_model_selection(model_name=_OTHER_MODEL)

        task = asyncio.create_task(command())
        try:
            await asyncio.wait_for(gateway.entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            gateway.release.set()
            await applier.record_if_changed()
            await applier.record_if_changed()
            assert len(await desk.settings_records()) == 2
            (line,) = await desk.settings_lines(session=session)
            assert line.payload.metadata["request_id"] == "committed-command"
        finally:
            gateway.release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await gateway.close()

    @pytest.mark.parametrize("cancel_history", [False, True])
    async def test_history_interruption_keeps_pending_transition(
        self, desk: SettingsDesk, cancel_history: bool
    ) -> None:
        """History retry uses the original ID and does not repeat the SQLite write."""

        class InterruptedHistorySession(SloAgentSession):
            """Hold or fail the public history append before its real write."""

            entered: asyncio.Event
            release: asyncio.Event
            fail: bool = True

            async def record_settings_changed(
                self, *, previous: SessionSettingsDAO, current: SessionSettingsDAO, request_id: str
            ) -> bool:
                """Delegate successful writes to the filesystem history store."""
                if self.fail:
                    self.entered.set()
                    if cancel_history:
                        await self.release.wait()
                    else:
                        raise OSError("test history unavailable")
                return await super().record_settings_changed(
                    previous=previous, current=current, request_id=request_id
                )

        session = desk.build_session(session_type=InterruptedHistorySession)
        assert isinstance(session, InterruptedHistorySession)
        session.entered = asyncio.Event()
        session.release = asyncio.Event()
        await desk.gateway.register_agent(session_id=desk.session_id, name="test")
        applier = SessionSettingsApplier(
            gateway=desk.gateway, session=session, participant_id=desk.session_id
        )
        await applier.record_if_changed()

        async def command() -> None:
            """Publish a command transition through SQLite and history."""
            async with applier.command_change(request_id="history-command"):
                await session.prepare_model_selection(model_name=_OTHER_MODEL)

        task = asyncio.create_task(command())
        try:
            await asyncio.wait_for(session.entered.wait(), timeout=2)
            if cancel_history:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await asyncio.wait_for(task, timeout=2)
            session.fail = False
            session.release.set()
            async with applier.command_change(request_id="next-command"):
                await session.prepare_model_selection(model_name=_START_MODEL)
            await applier.record_if_changed()
            lines = await desk.settings_lines(session=session)
            assert [line.payload.metadata["request_id"] for line in lines] == [
                "history-command",
                "next-command",
            ]
            assert len(await desk.settings_records()) == 3
        finally:
            session.release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("tree_history", [False, True])
@pytest.mark.parametrize("cancel_write", [False, True])
async def test_durable_settings_retry_after_event_before_metadata(
    desk: SettingsDesk, tmp_path: Path, cancel_write: bool, tree_history: bool
) -> None:
    """Retained retries reconcile a real event even before its metadata commits."""
    import json
    import threading

    from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore

    from src.agents.slo_agent.history.tree_store import TreeBasedFilesystemSessionHistoryStore

    entered = threading.Event()
    release = threading.Event()
    failed = False

    def write_metadata(*, path: Path, payload: str) -> None:
        """Gate the external filesystem write, then use the real atomic writer."""
        nonlocal failed
        if json.loads(payload)["latest_sequence"] == 1 and not failed:
            failed = True
            entered.set()
            if cancel_write:
                assert release.wait(timeout=5)
            else:
                raise OSError("metadata unavailable after durable event")
        FilesystemSessionHistoryStore.write_metadata_file(path=path, payload=payload)

    store = FilesystemSessionHistoryStore(root=tmp_path / "history", metadata_writer=write_metadata)
    session = SloAgentSession(
        workdir=tmp_path,
        session_id=str(desk.session_id),
        config=SessionConfigDAO(workdir=tmp_path, model_name=_START_MODEL),
        history_store=TreeBasedFilesystemSessionHistoryStore(flat_store=store) if tree_history else store,
        enable_history=True,
    )
    await desk.gateway.register_agent(session_id=desk.session_id, name="test")
    applier = SessionSettingsApplier(gateway=desk.gateway, session=session, participant_id=desk.session_id)
    await applier.record_if_changed()

    async def command() -> None:
        """Publish the original attributed model transition."""
        async with applier.command_change(request_id="durable-command"):
            await session.prepare_model_selection(model_name=_OTHER_MODEL)

    task = asyncio.create_task(command())
    retry: Optional[asyncio.Task[None]] = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        events_path = store.root / session.session_id / "events.jsonl"
        original = json.loads(events_path.read_text().strip())
        assert original["payload"]["metadata"]["request_id"] == "durable-command"
        if cancel_write:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
            retry = asyncio.create_task(applier.record_if_changed())
            await asyncio.sleep(0.05)
            assert not retry.done(), "retry must wait for the still-running append owner"
            assert len(events_path.read_text().splitlines()) == 1
        else:
            await asyncio.wait_for(task, timeout=2)
        release.set()
        if retry is not None:
            await asyncio.wait_for(retry, timeout=2)
        await applier.record_if_changed()
        metadata = await store.read_metadata(session_id=session.session_id)
        assert metadata.latest_sequence == 1
        async with applier.command_change(request_id="next-command"):
            await session.prepare_model_selection(model_name=_START_MODEL)
        lines = await desk.settings_lines(session=session)
        assert [line.payload.metadata["request_id"] for line in lines] == ["durable-command", "next-command"]
        assert lines[0].event_id == original["event_id"]
        assert lines[0].payload.metadata["previous_model_name"] == _START_MODEL
        assert lines[0].payload.metadata["model_name"] == _OTHER_MODEL
        assert [line.sequence for line in lines] == [1, 2]
        if tree_history:
            assert lines[1].payload.metadata["parent_entry_id"] == lines[0].event_id
        # A new store has no session cache or retained operation to help it.
        reopened = TreeBasedFilesystemSessionHistoryStore(root=store.root)
        reopened.seed_last_entry_id(entry_id=lines[-1].event_id)
        replay = lines[0].model_copy(update={"event_id": str(uuid4())})
        reconciled = await reopened.append_event(event=replay)
        assert reconciled.event_id == lines[0].event_id
        assert len(await reopened.load_events(session_id=session.session_id)) == 2
        following = await reopened.append_event(
            event=lines[-1].model_copy(
                update={
                    "event_id": str(uuid4()),
                    "payload": lines[-1].payload.model_copy(
                        update={"metadata": {"request_id": "third-command"}}
                    ),
                }
            )
        )
        assert following.sequence == 3
        assert following.payload.metadata["parent_entry_id"] == lines[-1].event_id
        assert len(await desk.settings_records()) == 3
    finally:
        release.set()
        await asyncio.gather(task, *([retry] if retry is not None else []), return_exceptions=True)
