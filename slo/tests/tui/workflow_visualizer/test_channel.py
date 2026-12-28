"""The visualizer's own queue user: opened once, told about its rows, closed once (124 a.4 §8.2).

Every test uses a real SQLite queue under ``tmp_path``. The gateway passed to
the channel only delays or refuses single calls, which a screen cannot time;
results are read back through a second gateway on the same file, as another
process would.
"""

from __future__ import annotations

import asyncio
import getpass
import logging
import socket
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Optional
from uuid import UUID, uuid4

import pytest

from src.channels.dao import ChannelDAO, ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.tui.channel.agent_messenger import AgentMessenger
from src.tui.workflow_visualizer.channel import VisualizerChannel

_ORCHESTRATOR_SESSION_ID: str = "0f1e2d3c-4b5a-4978-8695-a4b3c2d1e0f9"


def _queue_path(*, tmp_path: Path) -> Path:
    """Return the queue file every gateway in one test shares."""
    return tmp_path / "channels" / "channels.db"


class HeldOpenGateway(ChannelGateway):
    """A real gateway whose ``open`` waits until the test releases it."""

    def __init__(self, *, repository: ChannelRepository, is_close_user_failing: bool = False) -> None:
        """Wrap one real repository and hold its opening.

        Args:
            repository (ChannelRepository): Unopened repository on a temp file.
            is_close_user_failing (bool, optional): True refuses every
                ``close_user``. Defaults to False.
        """
        super().__init__(repository=repository)
        self.release_open: asyncio.Event = asyncio.Event()
        self.open_started: asyncio.Event = asyncio.Event()
        self.open_calls: int = 0
        self._is_close_user_failing: bool = is_close_user_failing

    async def open(self) -> None:
        """Count the call, wait for the release, then open the real queue."""
        self.open_calls += 1
        self.open_started.set()
        await self.release_open.wait()
        await super().open()

    async def close_user(self, *, participant_id: UUID) -> None:
        """Close the user in the real queue unless configured to fail.

        Args:
            participant_id (UUID): User to close.

        Raises:
            sqlite3.OperationalError: This gateway refuses to close users.
        """
        if self._is_close_user_failing:
            raise sqlite3.OperationalError("database is locked: /secret/path/channels.db")
        await super().close_user(participant_id=participant_id)


@pytest.fixture
async def observer(tmp_path: Path) -> AsyncIterator[ChannelGateway]:
    """Yield a second open gateway on the same queue file, standing in for another process."""
    gateway: ChannelGateway = ChannelGateway(
        repository=ChannelRepository(db_path=_queue_path(tmp_path=tmp_path))
    )
    await gateway.open()
    yield gateway
    await gateway.close()


def _channel(*, gateway: ChannelGateway, notices: Optional[list[str]] = None) -> VisualizerChannel:
    """Build the channel under test; notices are recorded in ``notices``."""
    shown: list[str] = notices if notices is not None else []
    return VisualizerChannel(
        gateway=gateway,
        orchestrator_session_id=_ORCHESTRATOR_SESSION_ID,
        show_notice=shown.append,
    )


async def test_concurrent_callers_share_one_opening(tmp_path: Path, observer: ChannelGateway) -> None:
    """A10: a cancelled caller leaves the one opening running for the callers still waiting."""
    gateway: HeldOpenGateway = HeldOpenGateway(
        repository=ChannelRepository(db_path=_queue_path(tmp_path=tmp_path))
    )
    channel: VisualizerChannel = _channel(gateway=gateway)
    callers: list[asyncio.Task[ParticipantDAO]] = [
        asyncio.create_task(channel.registered_user()) for _caller in range(3)
    ]
    try:
        async with asyncio.timeout(10):
            await gateway.open_started.wait()
            callers[0].cancel()
            await asyncio.wait({callers[0]})
            assert callers[0].cancelled()
            assert not callers[1].done() and not callers[2].done()
            gateway.release_open.set()
            second, third = await asyncio.gather(callers[1], callers[2])

        assert second == third == await channel.registered_user()
        assert gateway.open_calls == 1
        assert await observer.count_participants() == 1
        assert second.kind == "user"
        assert second.name == f"{getpass.getuser()} (visualizer {_ORCHESTRATOR_SESSION_ID[:8]})"
        assert second.external_ref == f"visualizer:{_ORCHESTRATOR_SESSION_ID}"
        assert second.channel_id is not None
        stored_channel: Optional[ChannelDAO] = await observer.find_channel(channel_id=second.channel_id)
        assert stored_channel is not None
        assert (stored_channel.kind, stored_channel.name) == ("tui", f"visualizer@{socket.gethostname()}")
        assert stored_channel.id == ChannelGateway.stable_channel_id(kind="tui", name=stored_channel.name)
    finally:
        await channel.close()


async def test_failed_opening_is_reported_and_the_next_call_tries_again(tmp_path: Path) -> None:
    """§5.3: every waiting caller gets the error; the next call opens the repaired queue."""
    blocked_directory: Path = _queue_path(tmp_path=tmp_path).parent
    blocked_directory.write_text("not a directory", encoding="utf-8")
    channel: VisualizerChannel = _channel(
        gateway=ChannelGateway(repository=ChannelRepository(db_path=_queue_path(tmp_path=tmp_path)))
    )
    try:
        outcomes: list[ParticipantDAO | BaseException] = await asyncio.gather(
            channel.registered_user(), channel.registered_user(), return_exceptions=True
        )
        assert [type(outcome) for outcome in outcomes] == [FileExistsError, FileExistsError]

        blocked_directory.unlink()
        assert (await channel.registered_user()).status == "open"
    finally:
        await channel.close()


async def test_notice_is_shown_and_reply_is_accepted(tmp_path: Path, observer: ChannelGateway) -> None:
    """A11: a notice is shown once, a reply never, and neither row stays pending."""
    gateway: ChannelGateway = ChannelGateway(
        repository=ChannelRepository(db_path=_queue_path(tmp_path=tmp_path))
    )
    notices: list[str] = []
    channel: VisualizerChannel = _channel(gateway=gateway, notices=notices)
    agent: ParticipantDAO = await observer.register_agent(
        session_id=UUID(_ORCHESTRATOR_SESSION_ID), name="orchestrator"
    )
    try:
        prompt: ChannelMessageDAO = await AgentMessenger(
            gateway=gateway, sender=channel
        ).send_prompt_to_agent(session_id=_ORCHESTRATOR_SESSION_ID, text="how far along?")
        user: ParticipantDAO = await channel.registered_user()
        assert prompt.sender_id == user.id
        reply: ChannelMessageDAO = await observer.send(
            new=NewMessageDAO(
                sender_id=agent.id,
                recipient_id=user.id,
                message_contents="phase 2 of 3",
                message_type="reply",
                in_reply_to_id=prompt.id,
            )
        )
        notice: ChannelMessageDAO = await observer.send(
            new=NewMessageDAO(
                sender_id=agent.id,
                recipient_id=user.id,
                message_contents="phase 2 finished",
                message_type="notice",
            )
        )
        async with asyncio.timeout(10):
            while await observer.list_pending_outbound_messages(recipient_ids=[user.id]):
                await asyncio.sleep(0.02)

        assert notices == ["phase 2 finished"]
        for row_id in (reply.id, notice.id):
            stored: Optional[ChannelMessageDAO] = await observer.find_message(message_id=row_id)
            assert stored is not None and stored.accepted_at is not None
    finally:
        await channel.close()


@pytest.mark.parametrize(
    argnames=("is_close_user_failing", "expected_status", "expected_log"),
    argvalues=[(False, "closed", []), (True, "open", ["visualizer_user_close_failed"])],
    ids=["user-closes", "user-close-fails"],
)
async def test_close_is_complete_and_repeatable(
    tmp_path: Path,
    observer: ChannelGateway,
    caplog: pytest.LogCaptureFixture,
    is_close_user_failing: bool,
    expected_status: str,
    expected_log: list[str],
) -> None:
    """A12: closing waits for a running opening, always closes the queue, and happens once."""
    gateway: HeldOpenGateway = HeldOpenGateway(
        repository=ChannelRepository(db_path=_queue_path(tmp_path=tmp_path)),
        is_close_user_failing=is_close_user_failing,
    )
    channel: VisualizerChannel = _channel(gateway=gateway)
    caller: asyncio.Task[ParticipantDAO] = asyncio.create_task(channel.registered_user())
    with caplog.at_level(logging.WARNING):
        async with asyncio.timeout(10):
            await gateway.open_started.wait()
            closing: asyncio.Task[None] = asyncio.create_task(channel.close())
            await asyncio.sleep(0.05)
            assert not closing.done()
            with pytest.raises(RuntimeError, match="Visualizer channel is closed"):
                await channel.registered_user()
            gateway.release_open.set()
            await closing
            user: ParticipantDAO = await caller
            await channel.close()

    stored: Optional[ParticipantDAO] = await observer.find_participant(participant_id=user.id)
    assert stored is not None and stored.status == expected_status
    with pytest.raises(RuntimeError):
        await gateway.count_participants()
    assert [record.getMessage() for record in caplog.records] == expected_log
    assert "/secret/path" not in caplog.text

    late_notice: ChannelMessageDAO = await observer.send(
        new=NewMessageDAO(
            sender_id=(await observer.register_agent(session_id=uuid4(), name="worker")).id,
            recipient_id=user.id,
            message_contents="after quitting",
            message_type="notice",
        )
    )
    pending: list[ChannelMessageDAO] = await observer.list_pending_outbound_messages(recipient_ids=[user.id])
    assert [row.id for row in pending] == [late_notice.id]
