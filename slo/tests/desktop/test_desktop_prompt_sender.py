"""Domain tests for DesktopPromptSender (113.a.2.2 §5, acceptance A3, A4 and A7).

Real ``channels.db``, real lease files and a real ``session.json`` through the conftest
fixtures. The sender is composed exactly as the helper composes it; no collaborator is
patched. The only doubles are the scripted lease expiry and participant closure, which
are produced by the real lease store and the real gateway.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.dao import ChannelDAO, ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.desktop.prompts.dao import MAX_PROMPT_CHARS, PromptReceiptDAO
from src.desktop.prompts.sender import DesktopPromptSender
from src.desktop.protocol import DesktopRequestError
from src.desktop.sessions.finder import LiveSessionFinder
from tests.desktop.conftest import build_session_finder, open_live_signals, register_session_metadata

DESKTOP_HOST_NAME: str = "test-host"
DESKTOP_OS_USER: str = "sid"
EXPIRING_LEASE_TTL_SECONDS: float = 0.01
"""A lease this short is expired by the time the sender asks for liveness."""


@pytest.fixture
def live_session_finder(
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> LiveSessionFinder:
    """Return the real finder over the test's stores, as the helper composes it.

    Args:
        session_history_store (FilesystemSessionHistoryStore): Real history store.
        lease_store (SessionOwnershipLeaseStore): Real lease store.
        channel_gateway (ChannelGateway): Open gateway holding the agent participants.

    Returns:
        LiveSessionFinder: Finder reading the real clock.
    """
    return build_session_finder(
        history_store=session_history_store,
        lease_store=lease_store,
        gateway=channel_gateway,
    )


@pytest.fixture
async def prompt_sender(
    channel_gateway: ChannelGateway,
    live_session_finder: LiveSessionFinder,
) -> AsyncIterator[DesktopPromptSender]:
    """Create the real sender for this machine and close its user presence on teardown.

    Args:
        channel_gateway (ChannelGateway): Open gateway.
        live_session_finder (LiveSessionFinder): Real finder.

    Yields:
        DesktopPromptSender: The sender registered for ``DESKTOP_HOST_NAME`` and ``DESKTOP_OS_USER``.
    """
    sender: DesktopPromptSender = await DesktopPromptSender.create(
        gateway=channel_gateway,
        finder=live_session_finder,
        host_name=DESKTOP_HOST_NAME,
        os_user=DESKTOP_OS_USER,
    )
    try:
        yield sender
    finally:
        await sender.close()


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """Return an existing project directory for session metadata.

    Args:
        tmp_path (Path): Per-test directory.

    Returns:
        Path: The project directory.
    """
    workdir: Path = tmp_path / "project"
    workdir.mkdir()
    return workdir


@pytest.fixture
async def live_session_id(
    project_dir: Path,
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> str:
    """Return a session that looks like a running TUI: metadata, a lease and a fresh participant.

    Args:
        project_dir (Path): Project directory for the session.
        session_history_store (FilesystemSessionHistoryStore): Real history store.
        lease_store (SessionOwnershipLeaseStore): Real lease store.
        channel_gateway (ChannelGateway): Open gateway.

    Returns:
        str: The canonical session id.
    """
    session_id: str = str(uuid4())
    await register_session_metadata(
        history_store=session_history_store, session_id=session_id, workdir=project_dir
    )
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
    return session_id


async def desktop_user_of(*, channel_gateway: ChannelGateway) -> ParticipantDAO:
    """Return the one desktop user registered for this machine's test identity.

    Args:
        channel_gateway (ChannelGateway): Open gateway.

    Returns:
        ParticipantDAO: The desktop user; the test asserts there is exactly one.
    """
    channel_id: UUID = ChannelGateway.stable_channel_id(kind="desktop", name=f"desktop@{DESKTOP_HOST_NAME}")
    desktop_users: list[ParticipantDAO] = await channel_gateway.channel_users(channel_id=channel_id)
    assert len(desktop_users) == 1
    return desktop_users[0]


async def conversation_rows(*, channel_gateway: ChannelGateway, session_id: str) -> list[ChannelMessageDAO]:
    """Return every row in one session's conversation, in index order.

    Args:
        channel_gateway (ChannelGateway): Open gateway.
        session_id (str): Session whose conversation to read.

    Returns:
        list[ChannelMessageDAO]: The conversation rows.
    """
    return await channel_gateway.list_conversation_messages(agent_session_id=UUID(session_id))


class TestSendPrompt:
    """Admission of a desktop prompt into the session's queue (§5.2)."""

    async def test_send_queues_one_prompt_row_for_the_live_session(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A live session gets one prompt row from the desktop user; the text is stored trimmed."""
        client_message_id: UUID = uuid4()

        receipt: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id,
            client_message_id=client_message_id,
            text="  List the files here \n",
        )

        assert receipt.client_message_id == client_message_id
        assert receipt.session_id == live_session_id
        assert receipt.state == "queued"
        assert receipt.message_index == 1
        prompt_row: ChannelMessageDAO | None = await channel_gateway.find_message(
            message_id=client_message_id
        )
        assert prompt_row is not None
        desktop_user: ParticipantDAO = await desktop_user_of(channel_gateway=channel_gateway)
        assert prompt_row.sender_id == desktop_user.id
        assert prompt_row.recipient_id == channel_participant_id_for_session(session_id=live_session_id)
        assert prompt_row.message_type == "prompt"
        assert prompt_row.message_contents == "List the files here"
        assert prompt_row.forced_at is None

    async def test_prompt_at_the_length_limit_is_accepted(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
    ) -> None:
        """Text of exactly MAX_PROMPT_CHARS characters is admitted."""
        receipt: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id,
            client_message_id=uuid4(),
            text="x" * MAX_PROMPT_CHARS,
        )

        assert receipt.state == "queued"

    async def test_same_prompt_resent_returns_the_original_receipt_without_a_second_row(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A resend with the same id and text returns the stored receipt and adds no row."""
        client_message_id: UUID = uuid4()
        first: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id, client_message_id=client_message_id, text="same"
        )

        resent: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id, client_message_id=client_message_id, text="same"
        )

        assert resent == first
        rows: list[ChannelMessageDAO] = await conversation_rows(
            channel_gateway=channel_gateway, session_id=live_session_id
        )
        assert len(rows) == 1

    async def test_conflicting_resend_rejected(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A3: the same id with different text is idempotency_conflict; no new row."""
        client_message_id: UUID = uuid4()
        await prompt_sender.send_prompt(
            session_id=live_session_id, client_message_id=client_message_id, text="first text"
        )

        with pytest.raises(DesktopRequestError) as conflict:
            await prompt_sender.send_prompt(
                session_id=live_session_id, client_message_id=client_message_id, text="different text"
            )

        assert conflict.value.error.code == "idempotency_conflict"
        rows: list[ChannelMessageDAO] = await conversation_rows(
            channel_gateway=channel_gateway, session_id=live_session_id
        )
        assert [row.message_contents for row in rows] == ["first text"]

    @pytest.mark.parametrize(
        "make_unavailable",
        [
            pytest.param(None, id="lease_missing"),
            pytest.param("expire_lease", id="lease_expired"),
            pytest.param("close_participant", id="participant_closed"),
        ],
    )
    async def test_unavailable_session_queues_nothing(
        self,
        prompt_sender: DesktopPromptSender,
        project_dir: Path,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        make_unavailable: str | None,
    ) -> None:
        """A4: no live lease, an expired lease or a closed participant gives session_unavailable; no row."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=project_dir
        )
        await _make_session_unavailable(
            scenario=make_unavailable,
            session_id=session_id,
            lease_store=lease_store,
            channel_gateway=channel_gateway,
        )
        client_message_id: UUID = uuid4()

        with pytest.raises(DesktopRequestError) as unavailable:
            await prompt_sender.send_prompt(
                session_id=session_id, client_message_id=client_message_id, text="hello"
            )

        assert unavailable.value.error.code == "session_unavailable"
        assert await channel_gateway.find_message(message_id=client_message_id) is None
        assert await conversation_rows(channel_gateway=channel_gateway, session_id=session_id) == []

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("", id="empty"),
            pytest.param(" \n\t ", id="blank"),
            pytest.param("x" * (MAX_PROMPT_CHARS + 1), id="too_long"),
        ],
    )
    async def test_invalid_prompt_queues_nothing(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
        text: str,
    ) -> None:
        """Empty, blank or over-limit text is invalid_prompt even for a live session; no row."""
        client_message_id: UUID = uuid4()

        with pytest.raises(DesktopRequestError) as invalid:
            await prompt_sender.send_prompt(
                session_id=live_session_id, client_message_id=client_message_id, text=text
            )

        assert invalid.value.error.code == "invalid_prompt"
        assert await channel_gateway.find_message(message_id=client_message_id) is None


class TestPromptReceipt:
    """Receipt states follow the queue row (§5.3, §5.4)."""

    async def test_receipt_is_accepted_once_the_agent_takes_the_row(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """The poller's acceptance of the row makes the receipt accepted."""
        receipt: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id, client_message_id=uuid4(), text="take this"
        )
        await channel_gateway.accept(message_id=receipt.client_message_id)

        current: PromptReceiptDAO = await prompt_sender.get_prompt_receipt(
            client_message_id=receipt.client_message_id
        )

        assert current.state == "accepted"
        assert current.message_index == receipt.message_index

    async def test_receipt_is_cancelled_with_the_stored_reason(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A cancelled row reports cancelled and carries the cancel reason."""
        receipt: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id, client_message_id=uuid4(), text="drop this"
        )
        await channel_gateway.cancel(message_id=receipt.client_message_id, reason="operator")

        current: PromptReceiptDAO = await prompt_sender.get_prompt_receipt(
            client_message_id=receipt.client_message_id
        )

        assert current.state == "cancelled"
        assert current.cancel_reason == "operator"

    async def test_receipt_is_answered_once_the_reply_row_exists(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """The reply the run writes (stable reply id) makes the receipt answered."""
        receipt: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id, client_message_id=uuid4(), text="answer this"
        )
        request: ChannelMessageDAO | None = await channel_gateway.find_message(
            message_id=receipt.client_message_id
        )
        assert request is not None
        await channel_gateway.accept(message_id=request.id)
        await ReplyWriter(gateway=channel_gateway).write(
            request=request,
            outcome=TurnOutcomeDAO(status="completed", final_text="done"),
        )

        current: PromptReceiptDAO = await prompt_sender.get_prompt_receipt(
            client_message_id=receipt.client_message_id
        )

        assert current.state == "answered"

    async def test_receipt_for_an_unknown_id_is_prompt_not_found(
        self,
        prompt_sender: DesktopPromptSender,
    ) -> None:
        """A receipt read for an id nobody stored reveals nothing and is prompt_not_found."""
        with pytest.raises(DesktopRequestError) as missing:
            await prompt_sender.get_prompt_receipt(client_message_id=uuid4())

        assert missing.value.error.code == "prompt_not_found"

    async def test_receipt_hidden_from_other_senders(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A7: a row sent by a CLI user is not this desktop's prompt; its receipt is prompt_not_found."""
        cli_channel: ChannelDAO = await channel_gateway.register_channel(kind="cli", name="cli@test-host")
        cli_user: ParticipantDAO = await channel_gateway.register_user(
            channel_id=cli_channel.id, name="sid (cli)", external_ref="sid"
        )
        cli_row: ChannelMessageDAO = await channel_gateway.send(
            new=NewMessageDAO(
                id=uuid4(),
                sender_id=cli_user.id,
                recipient_id=channel_participant_id_for_session(session_id=live_session_id),
                message_contents="sent from the shell",
                channel_id=cli_channel.id,
            )
        )

        with pytest.raises(DesktopRequestError) as hidden:
            await prompt_sender.get_prompt_receipt(client_message_id=cli_row.id)

        assert hidden.value.error.code == "prompt_not_found"


class TestDesktopIdentityAndReplies:
    """One desktop identity per machine and OS user; replies acknowledged by the sweep (§3.1, §5.5)."""

    async def test_create_registers_one_desktop_channel_and_user(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_finder: LiveSessionFinder,
        channel_gateway: ChannelGateway,
    ) -> None:
        """Building a second sender for the same host and login reuses the same user."""
        first_user: ParticipantDAO = await desktop_user_of(channel_gateway=channel_gateway)
        second_sender: DesktopPromptSender = await DesktopPromptSender.create(
            gateway=channel_gateway,
            finder=live_session_finder,
            host_name=DESKTOP_HOST_NAME,
            os_user=DESKTOP_OS_USER,
        )
        try:
            second_user: ParticipantDAO = await desktop_user_of(channel_gateway=channel_gateway)
        finally:
            await second_sender.close()

        channel: ChannelDAO | None = await channel_gateway.find_channel(
            channel_id=ChannelGateway.stable_channel_id(kind="desktop", name=f"desktop@{DESKTOP_HOST_NAME}")
        )
        assert channel is not None
        assert channel.kind == "desktop"
        assert channel.name == f"desktop@{DESKTOP_HOST_NAME}"
        assert second_user.id == first_user.id
        assert first_user.name == f"{DESKTOP_OS_USER} (desktop)"
        assert first_user.external_ref == DESKTOP_OS_USER

    async def test_close_keeps_pending_prompts(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """Closing the desktop presence marks the user closed and leaves its queued prompt pending."""
        receipt: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id, client_message_id=uuid4(), text="still waiting"
        )

        await prompt_sender.close()

        desktop_user: ParticipantDAO = await desktop_user_of(channel_gateway=channel_gateway)
        assert desktop_user.status == "closed"
        pending: ChannelMessageDAO | None = await channel_gateway.find_message(
            message_id=receipt.client_message_id
        )
        assert pending is not None
        assert pending.accepted_at is None
        assert pending.cancelled_at is None

    async def test_sweep_accepts_each_pending_reply_once(
        self,
        prompt_sender: DesktopPromptSender,
        live_session_id: str,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A5 (domain half): the sweep accepts the pending reply once; repeats accept nothing."""
        receipt: PromptReceiptDAO = await prompt_sender.send_prompt(
            session_id=live_session_id, client_message_id=uuid4(), text="reply to me"
        )
        request: ChannelMessageDAO | None = await channel_gateway.find_message(
            message_id=receipt.client_message_id
        )
        assert request is not None
        await ReplyWriter(gateway=channel_gateway).write(
            request=request,
            outcome=TurnOutcomeDAO(status="completed", final_text="the answer"),
        )
        desktop_user: ParticipantDAO = await desktop_user_of(channel_gateway=channel_gateway)

        first_sweep: int = await prompt_sender.accept_pending_replies()
        second_sweep: int = await prompt_sender.accept_pending_replies()

        assert first_sweep == 1
        assert second_sweep == 0
        assert await channel_gateway.list_pending_outbound_messages(recipient_ids=[desktop_user.id]) == []


async def _make_session_unavailable(
    *,
    scenario: str | None,
    session_id: str,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> None:
    """Put a session into one of the unavailable states the sender must refuse.

    Args:
        scenario (str | None): ``None`` for no lease, ``expire_lease`` or ``close_participant``.
        session_id (str): Canonical session id with metadata already written.
        lease_store (SessionOwnershipLeaseStore): Real lease store.
        channel_gateway (ChannelGateway): Open gateway.
    """
    if scenario is None:
        return
    if scenario == "expire_lease":
        await open_live_signals(
            lease_store=lease_store,
            gateway=channel_gateway,
            session_id=session_id,
            ttl_seconds=EXPIRING_LEASE_TTL_SECONDS,
        )
        await asyncio.sleep(EXPIRING_LEASE_TTL_SECONDS * 10)
        return
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
    await channel_gateway.close_agent(session_id=UUID(session_id), reason="session_closed")
