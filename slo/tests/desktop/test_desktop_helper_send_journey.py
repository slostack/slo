"""Journey tests for sending a prompt from the desktop through ``slo desktop-helper`` (113.a.2.2 §9).

Acceptance A1, A2, A5 and A6. The test process plays the running TUI: a real ``SloAgentSession``
with a scripted ``FauxChatModel`` at the provider boundary, a real ``ChannelPoller`` and a real
lease for its own pid. The desktop side is the real helper, started as a subprocess against the
same ``SLO_HOME``, so every prompt crosses a process boundary through ``channels.db``.
"""

from __future__ import annotations

import asyncio
import getpass
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.channel_delivery.boundary_inbox import ChannelBoundaryInbox
from src.agents.slo_agent.channel_delivery.poller import ChannelPoller, channel_participant_id_for_session
from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import ChannelMessageDAO
from src.channels.gateway import ChannelGateway
from src.desktop.prompts.dao import PromptReceiptDAO
from src.desktop.prompts.sender import DesktopPromptSender
from tests.agents.slo_agent.channel_delivery.test_channel_poller import SessionTurnRunner
from tests.desktop.conftest import (
    HELPER_ARGV,
    DesktopHelperProcess,
    JsonFrame,
    build_session_finder,
    desktop_helper_process,
    open_live_signals,
    register_session_metadata,
)

PROMPT_TEXT: str = "List the files here"
ANSWER_TEXT: str = "Here are the files."
JOURNEY_TIMEOUT_SECONDS: float = 15.0
POLL_INTERVAL_SECONDS: float = 0.02
"""How often the in-process poller and the test's receipt polling look at the queue."""


@dataclass(frozen=True)
class LiveSession:
    """A session the test process runs the way a TUI runs it.

    Attributes:
        session_id (str): Canonical session id, also the agent participant id.
        model (FauxChatModel): Scripted provider; its queue shrinks by one per model call.
        poller (ChannelPoller): The poller that runs queued prompts; tests pause it to hold a run.
    """

    session_id: str
    model: FauxChatModel
    poller: ChannelPoller


@pytest.fixture
async def live_session(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> AsyncIterator[LiveSession]:
    """Start a live session: metadata, a lease for this pid, a running poller and one scripted answer.

    Args:
        tmp_path (Path): Per-test directory for the project.
        session_history_store (FilesystemSessionHistoryStore): History store under the per-test SLO_HOME.
        lease_store (SessionOwnershipLeaseStore): Lease store under the same root.
        channel_gateway (ChannelGateway): Open gateway on the shared channels.db.

    Yields:
        LiveSession: The running session.
    """
    session_id: str = str(uuid4())
    project_dir: Path = tmp_path / "project"
    project_dir.mkdir()
    await register_session_metadata(
        history_store=session_history_store, session_id=session_id, workdir=project_dir
    )
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
    model: FauxChatModel = FauxChatModel(responses=[AIMessage(content=ANSWER_TEXT)])
    session: SloAgentSession = SloAgentSession(
        agent=SloAgent(llm=model, cwd=str(project_dir), tools=[]),
        workdir=project_dir,
        session_id=session_id,
        history_store=session_history_store,
        enable_history=True,
    )
    poller: ChannelPoller = ChannelPoller(
        gateway=channel_gateway,
        session=session,
        runner=SessionTurnRunner(session=session),
        replies=ReplyWriter(gateway=channel_gateway),
        boundary_inbox=ChannelBoundaryInbox(
            gateway=channel_gateway,
            agent_id=channel_participant_id_for_session(session_id=session_id),
        ),
        interval=POLL_INTERVAL_SECONDS,
    )
    await poller.start()
    try:
        yield LiveSession(session_id=session_id, model=model, poller=poller)
    finally:
        await poller.stop(reason="test_done")


async def request_send_prompt(
    helper: DesktopHelperProcess,
    *,
    session_id: str,
    client_message_id: str,
    text: str = PROMPT_TEXT,
) -> JsonFrame:
    """Send one ``send_prompt`` request through a helper and return its response frame.

    Args:
        helper (DesktopHelperProcess): Running helper.
        session_id (str): Recipient session id.
        client_message_id (str): Renderer-style id of the prompt.
        text (str): Prompt text.

    Returns:
        JsonFrame: The response frame.
    """
    return await helper.request(
        operation="send_prompt",
        payload={"session_id": session_id, "client_message_id": client_message_id, "text": text},
    )


async def request_receipt(helper: DesktopHelperProcess, *, client_message_id: str) -> JsonFrame:
    """Read one prompt's receipt through a helper and return its response frame.

    Args:
        helper (DesktopHelperProcess): Running helper.
        client_message_id (str): Id of a prompt this desktop sent.

    Returns:
        JsonFrame: The response frame.
    """
    return await helper.request(
        operation="get_prompt_receipt",
        payload={"client_message_id": client_message_id},
    )


async def wait_for_receipt_state(
    helper: DesktopHelperProcess,
    *,
    client_message_id: str,
    state: str,
) -> JsonFrame:
    """Poll the receipt through the helper until it reaches a state, and return that receipt frame.

    Args:
        helper (DesktopHelperProcess): Running helper that answers the receipt reads.
        client_message_id (str): Id of the prompt.
        state (str): The receipt state to wait for.

    Returns:
        JsonFrame: The response frame whose payload carries the awaited state.
    """
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    deadline: float = loop.time() + JOURNEY_TIMEOUT_SECONDS
    while True:
        frame: JsonFrame = await request_receipt(helper, client_message_id=client_message_id)
        assert frame["outcome"] == "ok", frame
        if frame["payload"]["state"] == state:
            return frame
        assert loop.time() < deadline, f"receipt never reached {state!r}: {frame['payload']}"
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def wait_until(*, description: str, predicate: Callable[[], Awaitable[bool]]) -> None:
    """Poll an async predicate until it holds, failing the test after the journey timeout.

    Args:
        description (str): What the test waits for, named in the failure message.
        predicate (Callable[[], Awaitable[bool]]): Reads the real state once per call.
    """
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    deadline: float = loop.time() + JOURNEY_TIMEOUT_SECONDS
    while not await predicate():
        assert loop.time() < deadline, f"timed out waiting for {description}"
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def desktop_user_id(*, channel_gateway: ChannelGateway) -> UUID:
    """Return the id of this machine's desktop user, as the helper registered it.

    Args:
        channel_gateway (ChannelGateway): Open gateway on the shared channels.db.

    Returns:
        UUID: The desktop user participant id.
    """
    channel_id: UUID = ChannelGateway.stable_channel_id(
        kind="desktop", name=f"desktop@{socket.gethostname()}"
    )
    desktop_users = await channel_gateway.channel_users(channel_id=channel_id)
    assert len(desktop_users) == 1
    return desktop_users[0].id


async def prompt_rows(*, channel_gateway: ChannelGateway, session_id: str) -> list[ChannelMessageDAO]:
    """Return the prompt rows in one session's conversation.

    Args:
        channel_gateway (ChannelGateway): Open gateway.
        session_id (str): Session whose conversation to read.

    Returns:
        list[ChannelMessageDAO]: Prompt rows in index order.
    """
    rows: list[ChannelMessageDAO] = await channel_gateway.list_conversation_messages(
        agent_session_id=UUID(session_id)
    )
    return [row for row in rows if row.message_type == "prompt"]


async def read_followed_events_until(helper: DesktopHelperProcess, *, kind: str) -> list[JsonFrame]:
    """Read history-follow events from a helper until one of the given kind arrives.

    Args:
        helper (DesktopHelperProcess): Helper holding the follow subscription.
        kind (str): Event kind that ends the read, such as ``run_completed``.

    Returns:
        list[JsonFrame]: Every event view delivered up to and including the awaited kind.
    """
    delivered: list[JsonFrame] = []
    while not any(event["kind"] == kind for event in delivered):
        frame: JsonFrame = await helper.read_frame()
        assert frame["event"] == "history_events", frame
        delivered.extend(frame["payload"]["page"]["events"])
    return delivered


class TestPromptRunsInLiveSession:
    """A1, A2, A5 and A6: one prompt, one run, one acknowledged reply, and a receipt that survives a restart."""

    async def test_prompt_runs_in_live_session(
        self,
        desktop_helper: DesktopHelperProcess,
        live_session: LiveSession,
        channel_gateway: ChannelGateway,
        session_history_store: FilesystemSessionHistoryStore,
    ) -> None:
        """A1: one prompt row from the desktop user runs in the live session and its history is followed."""
        client_message_id: str = str(uuid4())

        sent: JsonFrame = await request_send_prompt(
            desktop_helper, session_id=live_session.session_id, client_message_id=client_message_id
        )

        assert sent["outcome"] == "ok", sent
        assert sent["payload"]["client_message_id"] == client_message_id
        assert sent["payload"]["session_id"] == live_session.session_id
        assert sent["payload"]["message_index"] == 1
        prompt_row: ChannelMessageDAO | None = await channel_gateway.find_message(
            message_id=UUID(client_message_id)
        )
        assert prompt_row is not None
        assert prompt_row.sender_id == await desktop_user_id(channel_gateway=channel_gateway)
        assert prompt_row.recipient_id == UUID(live_session.session_id)
        assert prompt_row.message_contents == PROMPT_TEXT
        await wait_for_receipt_state(desktop_helper, client_message_id=client_message_id, state="answered")

        history: list[SessionHistoryEventDAO] = await session_history_store.load_events(
            session_id=live_session.session_id
        )
        user_events = [event for event in history if event.kind == "user_message"]
        assert [event.payload.metadata.get("channel_message_id") for event in user_events] == [
            client_message_id
        ]
        assert [event.payload.content for event in history if event.kind == "assistant_message"] == [
            ANSWER_TEXT
        ]
        assert "run_completed" in [event.kind for event in history]

        subscribed: JsonFrame = await desktop_helper.request(
            operation="follow_session_history",
            payload={"session_id": live_session.session_id, "after_sequence": 0},
        )
        assert subscribed["outcome"] == "ok", subscribed
        delivered: list[JsonFrame] = await read_followed_events_until(desktop_helper, kind="run_completed")
        assert [event["text"] for event in delivered if event["kind"] == "user_message"] == [PROMPT_TEXT]
        assert [event["text"] for event in delivered if event["kind"] == "assistant_message"] == [ANSWER_TEXT]
        assert [event["channel_message_id"] for event in delivered if event["kind"] == "user_message"] == [
            client_message_id
        ]

    async def test_resend_is_idempotent(
        self,
        desktop_helper: DesktopHelperProcess,
        live_session: LiveSession,
        channel_gateway: ChannelGateway,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """A2: one id raced by the helper and a second writer, then resent, is one row and one run.

        The second writer is a real DesktopPromptSender in the test process over the same channels.db,
        the cross-process race that remains possible under the one-helper rule (113.a.2.11). A second
        helper is refused, so the resends all go through the one helper.
        """
        client_message_id: str = str(uuid4())
        live_session.poller.pause(reason="test_holds_the_run")
        second_writer: DesktopPromptSender = await DesktopPromptSender.create(
            gateway=channel_gateway,
            finder=build_session_finder(
                history_store=session_history_store,
                lease_store=lease_store,
                gateway=channel_gateway,
            ),
            host_name=socket.gethostname(),
            os_user=getpass.getuser(),
        )

        try:
            raced: tuple[JsonFrame, PromptReceiptDAO] = await asyncio.gather(
                request_send_prompt(
                    desktop_helper, session_id=live_session.session_id, client_message_id=client_message_id
                ),
                second_writer.send_prompt(
                    session_id=live_session.session_id,
                    client_message_id=UUID(client_message_id),
                    text=PROMPT_TEXT,
                ),
            )
            resent: JsonFrame = await request_send_prompt(
                desktop_helper, session_id=live_session.session_id, client_message_id=client_message_id
            )
            helper_frame, writer_receipt = raced
            writer_payload: JsonFrame = writer_receipt.model_dump(mode="json")
            assert helper_frame["outcome"] == "ok", helper_frame
            assert resent["outcome"] == "ok", resent
            assert helper_frame["payload"] == writer_payload == resent["payload"]
            assert resent["payload"]["state"] == "queued"

            live_session.poller.resume()
            await wait_for_receipt_state(
                desktop_helper, client_message_id=client_message_id, state="answered"
            )
        finally:
            await second_writer.close()

        assert [
            row.id
            for row in await prompt_rows(channel_gateway=channel_gateway, session_id=live_session.session_id)
        ] == [UUID(client_message_id)]
        assert (
            len(live_session.model.queue) == 0
        ), "the scripted answer was consumed by exactly one model call"
        reply: ChannelMessageDAO | None = await channel_gateway.find_reply(message_id=UUID(client_message_id))
        assert reply is not None
        assert reply.message_contents == ANSWER_TEXT

    async def test_reply_is_acknowledged(
        self,
        desktop_helper: DesktopHelperProcess,
        live_session: LiveSession,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A5: once the run finishes the receipt is answered, the reply is accepted by the sweep, and nothing stays pending."""
        client_message_id: str = str(uuid4())
        await request_send_prompt(
            desktop_helper, session_id=live_session.session_id, client_message_id=client_message_id
        )
        await wait_for_receipt_state(desktop_helper, client_message_id=client_message_id, state="answered")
        reply_id: UUID = ReplyWriter.reply_id_for(request_id=UUID(client_message_id))

        async def reply_is_accepted() -> bool:
            reply: ChannelMessageDAO | None = await channel_gateway.find_message(message_id=reply_id)
            return reply is not None and reply.accepted_at is not None

        await wait_until(description="the reply sweep to accept the reply", predicate=reply_is_accepted)

        user_id: UUID = await desktop_user_id(channel_gateway=channel_gateway)
        assert await channel_gateway.list_pending_outbound_messages(recipient_ids=[user_id]) == []
        receipt: JsonFrame = await request_receipt(desktop_helper, client_message_id=client_message_id)
        assert receipt["payload"]["state"] == "answered"

    async def test_receipt_survives_helper_restart(
        self,
        tmp_path: Path,
        live_session: LiveSession,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A6: a helper killed after send is replaced; the receipt is unchanged and the prompt runs once."""
        client_message_id: str = str(uuid4())
        live_session.poller.pause(reason="test_holds_the_run")

        async with desktop_helper_process(
            argv=HELPER_ARGV, stderr_path=tmp_path / "before-crash.stderr"
        ) as before_crash:
            sent: JsonFrame = await request_send_prompt(
                before_crash, session_id=live_session.session_id, client_message_id=client_message_id
            )
            assert sent["outcome"] == "ok", sent
            before_crash.kill()

        async with desktop_helper_process(
            argv=HELPER_ARGV, stderr_path=tmp_path / "after-restart.stderr"
        ) as after_restart:
            receipt_after_restart: JsonFrame = await request_receipt(
                after_restart, client_message_id=client_message_id
            )
            resent: JsonFrame = await request_send_prompt(
                after_restart, session_id=live_session.session_id, client_message_id=client_message_id
            )
            assert receipt_after_restart["payload"] == sent["payload"]
            assert resent["payload"] == sent["payload"]
            assert len(live_session.model.queue) == 1, "the restart must not run the prompt"

            live_session.poller.resume()
            await wait_for_receipt_state(after_restart, client_message_id=client_message_id, state="answered")

        assert len(live_session.model.queue) == 0, "the prompt ran exactly once"
        assert (
            len(await prompt_rows(channel_gateway=channel_gateway, session_id=live_session.session_id)) == 1
        )
