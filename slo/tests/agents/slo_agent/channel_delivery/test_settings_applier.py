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


class SlowAfterSwitchSession(SloAgentSession):
    """Real session that pauses after a model switch commits, until the test releases it.

    The pause sits where a ``/model`` command has already changed the model but has not
    yet published it, so poller ticks can run in that window without patching.
    """

    model_switched: asyncio.Event
    publish_release: asyncio.Event

    async def prepare_model_selection(self, *, model_name: str) -> str:
        """Switch the model for real, signal it, then wait for release."""
        outcome: str = await super().prepare_model_selection(model_name=model_name)
        self.model_switched.set()
        await self.publish_release.wait()
        return outcome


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
        await desk.start_delivery(
            session=session,
            runner=RecordingTurnRunner(session=session),
            on_settings_changed=lambda: notified.append(session.active_model_name),
        )

        request: ChannelMessageDAO = await desk.request(model_name=_OTHER_MODEL)

        async def _accepted() -> bool:
            return (await desk.row(message_id=request.id)).accepted_at is not None

        await _wait_until(predicate=_accepted)
        assert session.active_model_name == _OTHER_MODEL
        records: list[ChannelMessageDAO] = await desk.settings_records()
        assert records[-1].in_reply_to_id == request.id
        assert SessionSettingsDAO.from_message(message=records[-1]).model_name == _OTHER_MODEL
        await _settle_ticks()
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
        """A4: poller ticks between ``/model`` applying and publishing never claim the change."""
        session: SloAgentSession = desk.build_session(session_type=SlowAfterSwitchSession)
        assert isinstance(session, SlowAfterSwitchSession)
        session.model_switched = asyncio.Event()
        session.publish_release = asyncio.Event()
        await session.start_channel_delivery(
            gateway=desk.gateway,
            runner=RecordingTurnRunner(session=session),
            interval=_FAST_INTERVAL,
            handle_slash_commands=True,
        )
        desk.started.append(session)
        command: ChannelMessageDAO = await desk.prompt(text=f"/model {_OTHER_MODEL}")

        await asyncio.wait_for(session.model_switched.wait(), timeout=10.0)
        await _settle_ticks()
        session.publish_release.set()

        async def _line_written() -> bool:
            return len(await desk.settings_lines(session=session)) == 1

        await _wait_until(predicate=_line_written)
        await _settle_ticks()

        (line,) = await desk.settings_lines(session=session)
        assert line.payload.metadata["request_id"] == str(command.id)
        assert line.payload.metadata["model_name"] == _OTHER_MODEL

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
