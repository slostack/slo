"""Journeys for ``slo session-host`` (113.a.2.4 §9 A1–A7 and A13).

Each journey builds a real ``SessionHost`` in the test process over the per-test
``SLO_HOME``: real ``owner.json`` leases, a real ``channels.db`` opened through a
``ChannelGateway``, and a real ``events.jsonl``. Control frames arrive through a real
``asyncio.StreamReader``; host frames are read back from a real file descriptor.
The only double is the provider boundary: a ``FauxChatModel`` reached through the
injected ``session_builder``. Nothing is patched.
"""

from __future__ import annotations

import ast
import asyncio
import fcntl
import inspect
import json
import os
import signal
import socket
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from uuid import UUID, uuid4

import pytest
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGenerationChunk
from pydantic import Field

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.session_host.host import SessionHost, build_strict_session
from src.agents.slo_agent.session_host.protocol import (
    HOST_FRAME_MAX_BYTES,
    HostFrameWriter,
    HostReadyFrameDAO,
)
from src.agents.slo_agent.session_host.runner import HostTurnRunner
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.ownership import (
    SessionOwnedElsewhereError,
    SessionOwnershipLeaseDAO,
    SessionOwnershipLeaseStore,
)
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import ChannelDAO, ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.cli.session_host_commands import (
    EXIT_FAILED,
    EXIT_OWNED_ELSEWHERE,
    build_host_session_config,
    enter_project_folder,
    run_session_host,
)
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.sessions.dao import LocalSessionSummaryDAO
from src.desktop.sessions.finder import LiveSessionFinder
from src.utils.json_line_stdio import FrameWriter

SLO_ROOT: Path = Path(__file__).resolve().parents[4]
"""The Slo package root (the directory holding ``src/`` and ``tests/``)."""

WAIT_SECONDS: float = 20.0
"""Upper bound for every wait on a background run, so a hang fails instead of stalling the suite."""

RACE_HEARTBEAT_SECONDS: float = 0.01
"""Heartbeat interval for tests that need renewals to happen while the test is looking."""

LEASE_RENEWAL_FAILURE_LIMIT: int = 2
"""Consecutive failed renewals after which the host gives the session up (mirrors the host's limit)."""

RENEWALS_ALWAYS_FAIL: int = 10**9
"""Scripted failure count that makes every renewal fail."""


class CallLog:
    """Prompt texts of every provider call, shared by all clones of one scripted model."""

    def __init__(self) -> None:
        """Start with no recorded calls."""
        self.calls: list[list[str]] = []


class RecordingChatModel(FauxChatModel):
    """Scripted provider double that records the prompt texts of each model call."""

    call_log: CallLog = Field(default_factory=CallLog, description="Calls recorded across clones.")

    def bind_tools(
        self,
        tools: list,
        *,
        tool_choice: Optional[str] = None,
        **kwargs: object,
    ) -> "RecordingChatModel":
        """Return a clone that keeps the scripted responses and the shared call log.

        Args:
            tools (list): Tool definitions the agent binds for one call.
            tool_choice (Optional[str]): Unused upstream tool-choice option.
            **kwargs (object): Unused LangChain passthrough.

        Returns:
            RecordingChatModel: Clone sharing this model's call log.
        """
        clone: RecordingChatModel = RecordingChatModel(responses=list(self.queue), call_log=self.call_log)
        clone.bound_tools = list(tools)
        return clone

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """Record the prompt texts of this call, then stream the scripted response.

        Args:
            messages (list[BaseMessage]): Prompt messages sent to the provider boundary.
            stop (Optional[list[str]]): Optional stop sequences.
            run_manager (Optional[AsyncCallbackManagerForLLMRun]): LangChain callback manager.
            **kwargs (object): Additional LangChain model options.

        Yields:
            ChatGenerationChunk: Chunks of the scripted response.
        """
        self.call_log.calls.append([str(message.content) for message in messages])
        async for chunk in super()._astream(messages=messages, stop=stop, run_manager=run_manager, **kwargs):
            yield chunk


class HeldChatModel(FauxChatModel):
    """Provider double whose first call starts, reports it, and then waits until the run is cancelled."""

    call_started: asyncio.Event = Field(description="Set when the held model call begins.")

    def bind_tools(
        self,
        tools: list,
        *,
        tool_choice: Optional[str] = None,
        **kwargs: object,
    ) -> "HeldChatModel":
        """Return a clone that keeps the hold and the start signal.

        Args:
            tools (list): Tool definitions the agent binds for one call.
            tool_choice (Optional[str]): Unused upstream tool-choice option.
            **kwargs (object): Unused LangChain passthrough.

        Returns:
            HeldChatModel: Clone sharing this model's start signal.
        """
        clone: HeldChatModel = HeldChatModel(responses=list(self.queue), call_started=self.call_started)
        clone.bound_tools = list(tools)
        return clone

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """Signal the start of the call, then wait; only cancellation ends it.

        Args:
            messages (list[BaseMessage]): Prompt messages sent to the provider boundary.
            stop (Optional[list[str]]): Optional stop sequences.
            run_manager (Optional[AsyncCallbackManagerForLLMRun]): LangChain callback manager.
            **kwargs (object): Additional LangChain model options.

        Yields:
            ChatGenerationChunk: Unreached; the call never returns on its own.
        """
        self.call_started.set()
        await asyncio.Event().wait()
        async for chunk in super()._astream(messages=messages, stop=stop, run_manager=run_manager, **kwargs):
            yield chunk


class FauxSessionBuilder:
    """Injected ``session_builder``: a real session whose only double is the scripted model."""

    def __init__(self, *, model: FauxChatModel) -> None:
        """Bind the scripted model that every built session uses.

        Args:
            model (FauxChatModel): Provider-boundary double for the built sessions.
        """
        self._model: FauxChatModel = model
        self.sessions: list[SloAgentSession] = []
        self.configs: list[SessionConfigDAO] = []

    def __call__(self, config: SessionConfigDAO) -> SloAgentSession:
        """Build one session over the resolved workdir and session id, with real history.

        Args:
            config (SessionConfigDAO): Config the host built for its workdir and resume id.

        Returns:
            SloAgentSession: A history-backed session ready for the host to own.
        """
        self.configs.append(config)
        session: SloAgentSession = SloAgentSession(
            agent=SloAgent(llm=self._model, cwd=str(config.workdir), tools=[]),
            workdir=config.workdir,
            session_id=config.session_id or str(uuid4()),
            history_store=FilesystemSessionHistoryStore(),
            enable_history=True,
        )
        self.sessions.append(session)
        return session


class RenewalProbeLeaseStore(SessionOwnershipLeaseStore):
    """Real lease store that counts renewals and can fail the first few, as an unavailable disk would.

    Injected through ``SessionHost(lease_store=...)``. Everything except the renewal counter
    and the scripted failures is the real store writing real ``owner.json`` files.
    """

    def __init__(self, *, history_root: Path, failing_renewals: int = 0) -> None:
        """Bind the real store and script how many renewals fail.

        Args:
            history_root (Path): History root that holds the ``owner.json`` files.
            failing_renewals (int, optional): The first this many renewals raise OSError. Defaults to 0.
        """
        super().__init__(history_root=history_root)
        self.renew_calls: int = 0
        self.refused_renewals: int = 0
        self.cancelled_renewals: int = 0
        self.failure_limit_reached: asyncio.Event = asyncio.Event()
        self._failing_renewals: int = failing_renewals

    async def renew(
        self,
        *,
        session_id: str,
        owner_id: str,
        ttl_seconds: float,
        owner_kind: Literal["tui", "desktop"],
    ) -> SessionOwnershipLeaseDAO:
        """Count the renewal, fail it while scripted to, and otherwise renew for real.

        Args:
            session_id (str): Session whose lease is renewed.
            owner_id (str): Owner that must still hold the lease.
            ttl_seconds (float): Lease time-to-live in seconds.
            owner_kind (Literal["tui", "desktop"]): Kind of window renewing the lease.

        Returns:
            SessionOwnershipLeaseDAO: The renewed lease.

        Raises:
            OSError: While the scripted failures last.
        """
        self.renew_calls += 1
        if self.renew_calls <= self._failing_renewals:
            if self.renew_calls == LEASE_RENEWAL_FAILURE_LIMIT:
                self.failure_limit_reached.set()
            raise OSError("lease store is unavailable")
        try:
            return await super().renew(
                session_id=session_id,
                owner_id=owner_id,
                ttl_seconds=ttl_seconds,
                owner_kind=owner_kind,
            )
        except SessionOwnedElsewhereError:
            self.refused_renewals += 1
            raise
        except asyncio.CancelledError:
            self.cancelled_renewals += 1
            raise


class UnopenableGateway(ChannelGateway):
    """Gateway whose database cannot be opened; records whether the host closed it."""

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Wrap the default repository and start unclosed.

        Args:
            repository (ChannelRepository): Repository over the per-test ``channels.db``.
        """
        super().__init__(repository=repository)
        self.close_calls: int = 0

    async def open(self) -> None:
        """Refuse to open, as a locked or unreadable database does.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("channels.db is locked")

    async def close(self) -> None:
        """Record the close, then close the (never opened) repository as the base class does."""
        self.close_calls += 1
        await super().close()


class RecordingCloseGateway(ChannelGateway):
    """Real gateway that records how many times the host closed it."""

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Wrap the default repository and start unclosed.

        Args:
            repository (ChannelRepository): Repository over the per-test ``channels.db``.
        """
        super().__init__(repository=repository)
        self.close_calls: int = 0

    async def close(self) -> None:
        """Record the close, then close the real repository."""
        self.close_calls += 1
        await super().close()


class HeldRegistrationGateway(ChannelGateway):
    """Real gateway whose agent registration waits at a gate, holding the poller's start mid-flight."""

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Wrap the default repository with a closed gate.

        Args:
            repository (ChannelRepository): Repository over the per-test ``channels.db``.
        """
        super().__init__(repository=repository)
        self.registration_entered: asyncio.Event = asyncio.Event()
        self.release_registration: asyncio.Event = asyncio.Event()

    async def register_agent(
        self, *, session_id: UUID, name: str, durable_inbox: bool = False
    ) -> ParticipantDAO:
        """Signal the registration, wait for the gate, then register for real.

        Args:
            session_id (UUID): Agent session id.
            name (str): Agent display name.
            durable_inbox (bool, optional): Whether the inbox outlives a closed process. Defaults to False.

        Returns:
            ParticipantDAO: The registered agent participant.
        """
        self.registration_entered.set()
        await self.release_registration.wait()
        return await super().register_agent(session_id=session_id, name=name, durable_inbox=durable_inbox)


def _live_session_finder(
    *, lease_store: SessionOwnershipLeaseStore, gateway: ChannelGateway
) -> LiveSessionFinder:
    """Build the real finder over the real stores, as the desktop helper does.

    Args:
        lease_store (SessionOwnershipLeaseStore): Lease store over the per-test history root.
        gateway (ChannelGateway): Open gateway that holds the agent participants.

    Returns:
        LiveSessionFinder: Finder reading the real history, leases and participants.
    """
    history_store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore()
    return LiveSessionFinder(
        lease_store=lease_store,
        gateway=gateway,
        history_store=history_store,
        history_reader=SessionHistoryReader(history_store=history_store),
    )


def _foreign_lease_json(*, session_id: str) -> str:
    """Return the ``owner.json`` body of a live lease held by another Slo window.

    Args:
        session_id (str): Session the foreign window owns.

    Returns:
        str: JSON of a lease that expires an hour from now.
    """
    lease: SessionOwnershipLeaseDAO = SessionOwnershipLeaseDAO(
        session_id=session_id,
        owner_kind="tui",
        owner_id="tui-foreign-window",
        pid=os.getpid(),
        host=socket.gethostname(),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    return lease.model_dump_json()


@contextmanager
def _held_session_lock(*, session_dir: Path) -> Iterator[None]:
    """Hold the session's ``owner.lock`` exclusively, so every lease write waits.

    Lease writes take the same ``flock``, so while this is held a renewal or a release blocks
    inside its worker thread. Releasing the lock lets them proceed in the order the OS picks.

    Args:
        session_dir (Path): The session's history directory that holds ``owner.lock``.

    Yields:
        None: While the lock is held.
    """
    descriptor: int = os.open(session_dir / "owner.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


class FrameSink:
    """A real descriptor the host writes its frames to, read back as JSON objects."""

    def __init__(self, *, path: Path, descriptor: int) -> None:
        """Bind the sink to an open append-mode file descriptor.

        Args:
            path (Path): File the descriptor writes to.
            descriptor (int): Open writable descriptor on ``path``.
        """
        self.path: Path = path
        self._descriptor: int = descriptor

    def host_frame_writer(self) -> HostFrameWriter:
        """Return the frame writer that writes the host's frames to this sink.

        Returns:
            HostFrameWriter: Writer over the sink's descriptor.
        """
        return HostFrameWriter(
            frame_writer=FrameWriter(descriptor=self._descriptor, max_line_bytes=HOST_FRAME_MAX_BYTES)
        )

    def frames(self) -> list[dict[str, Any]]:
        """Return every frame written so far, in order.

        Returns:
            list[dict[str, Any]]: Decoded frame objects.
        """
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture
def frames(tmp_path: Path) -> Iterator[FrameSink]:
    """Open a real append-mode descriptor for the host's frames.

    Args:
        tmp_path (Path): Pytest-owned directory holding the frame file.

    Yields:
        FrameSink: Sink whose descriptor the test's host writes to.
    """
    path: Path = tmp_path / "frames.jsonl"
    descriptor: int = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        yield FrameSink(path=path, descriptor=descriptor)
    finally:
        os.close(descriptor)


@pytest.fixture
def lease_store() -> SessionOwnershipLeaseStore:
    """Return the real lease store over the per-test history root.

    Returns:
        SessionOwnershipLeaseStore: Store whose ``owner.json`` files the hosts write.
    """
    return SessionOwnershipLeaseStore(history_root=FilesystemSessionHistoryStore().root)


@pytest.fixture
async def sender_gateway() -> AsyncIterator[ChannelGateway]:
    """Open one more real connection to the per-test ``channels.db`` for the test's senders.

    Yields:
        ChannelGateway: Open gateway the test sends and reads rows through.
    """
    gateway: ChannelGateway = ChannelGateway.at_default_path()
    await gateway.open()
    try:
        yield gateway
    finally:
        await gateway.close()


@pytest.fixture
async def desktop_user(sender_gateway: ChannelGateway) -> ParticipantDAO:
    """Register the operator: a desktop user, as the desktop's prompt sender does.

    Args:
        sender_gateway (ChannelGateway): Open gateway that holds the registration.

    Returns:
        ParticipantDAO: The operator participant that sends prompts.
    """
    channel: ChannelDAO = await sender_gateway.register_channel(kind="desktop", name="desktop@test")
    return await sender_gateway.register_user(channel_id=channel.id, name="tester (desktop)")


def _project_dir(*, tmp_path: Path) -> Path:
    """Create an empty project folder for a session to run in.

    Args:
        tmp_path (Path): Pytest-owned root.

    Returns:
        Path: The created, empty project folder.
    """
    project: Path = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return project


def _host(
    *,
    workdir: Path,
    resume_session_id: Optional[str],
    builder: FauxSessionBuilder,
    frames: FrameSink,
    lease_store: SessionOwnershipLeaseStore,
) -> SessionHost:
    """Compose a host from the test's real stores and the injected session builder.

    Args:
        workdir (Path): Project folder the host serves.
        resume_session_id (Optional[str]): Session to resume, or ``None`` for a new one.
        builder (FauxSessionBuilder): Injected session builder.
        frames (FrameSink): Where the host's frames go.
        lease_store (SessionOwnershipLeaseStore): Lease store over the per-test history root.

    Returns:
        SessionHost: A host that has not started yet.
    """
    return SessionHost(
        config_builder=build_host_session_config,
        workdir=workdir,
        resume_session_id=resume_session_id,
        lease_store=lease_store,
        session_builder=builder,
        frame_writer=frames.host_frame_writer(),
    )


def _lease_file(*, session_id: str) -> Path:
    """Return the ``owner.json`` path the lease store writes for one session.

    Args:
        session_id (str): Session whose lease file to locate.

    Returns:
        Path: ``<SLO_HOME>/sessions/history/<session_id>/owner.json``.
    """
    return FilesystemSessionHistoryStore().root / session_id / "owner.json"


def _control_line(*, frame: str, command_id: Optional[str] = None, command: Optional[str] = None) -> bytes:
    """Encode one host control frame from main as a stdin line.

    Args:
        frame (str): Frame name, e.g. ``shutdown`` or ``command``.
        command_id (Optional[str]): Idempotency id for a command frame. Defaults to None.
        command (Optional[str]): Command name for a command frame. Defaults to None.

    Returns:
        bytes: The frame as one JSON line with its newline.
    """
    body: dict[str, str | int] = {"protocol_version": 1, "frame": frame}
    if command_id is not None:
        body["command_id"] = command_id
    if command is not None:
        body["command"] = command
    return json.dumps(body).encode("utf-8") + b"\n"


async def _send_prompt(
    *,
    gateway: ChannelGateway,
    sender: ParticipantDAO,
    recipient_session_id: str,
    text: str,
) -> ChannelMessageDAO:
    """Queue one prompt row for the session's agent participant.

    Args:
        gateway (ChannelGateway): Open gateway that stores the row.
        sender (ParticipantDAO): Participant that sends the prompt.
        recipient_session_id (str): Session whose agent participant receives it.
        text (str): Prompt text.

    Returns:
        ChannelMessageDAO: The stored prompt row.
    """
    return await gateway.send(
        new=NewMessageDAO(
            sender_id=sender.id,
            recipient_id=channel_participant_id_for_session(session_id=recipient_session_id),
            message_contents=text,
            channel_id=sender.channel_id,
        )
    )


async def _wait_for_reply(
    *,
    gateway: ChannelGateway,
    recipient_id: UUID,
    request: ChannelMessageDAO,
) -> ChannelMessageDAO:
    """Wait until the session answers one prompt with a reply row to its sender.

    Args:
        gateway (ChannelGateway): Open gateway that reads the reply.
        recipient_id (UUID): The prompt's sender, who receives the reply.
        request (ChannelMessageDAO): The prompt being answered.

    Returns:
        ChannelMessageDAO: The reply row.
    """
    async with asyncio.timeout(WAIT_SECONDS):
        while True:
            replies: list[ChannelMessageDAO] = await gateway.list_pending_outbound_messages(
                recipient_ids=[recipient_id]
            )
            matching: list[ChannelMessageDAO] = [
                reply for reply in replies if reply.in_reply_to_id == request.id
            ]
            if matching:
                return matching[0]
            await asyncio.sleep(0.02)


async def _history(*, session_id: str) -> list[SessionHistoryEventDAO]:
    """Read the session's persisted events in order.

    Args:
        session_id (str): Session whose ``events.jsonl`` to read.

    Returns:
        list[SessionHistoryEventDAO]: Persisted events.
    """
    return await FilesystemSessionHistoryStore().load_events(session_id=session_id)


def _user_message_for(
    *, events: list[SessionHistoryEventDAO], channel_message_id: str
) -> SessionHistoryEventDAO:
    """Return the user_message event that carries one channel message id.

    Args:
        events (list[SessionHistoryEventDAO]): Persisted events.
        channel_message_id (str): Channel row id stored in the event metadata.

    Returns:
        SessionHistoryEventDAO: The matching user_message event.
    """
    matches: list[SessionHistoryEventDAO] = [
        event
        for event in events
        if event.kind == "user_message"
        and event.payload.metadata.get("channel_message_id") == channel_message_id
    ]
    assert len(matches) == 1
    return matches[0]


async def _start_host_running_a_held_prompt(
    *,
    tmp_path: Path,
    frames: FrameSink,
    lease_store: SessionOwnershipLeaseStore,
    sender_gateway: ChannelGateway,
    desktop_user: ParticipantDAO,
) -> tuple[SessionHost, str, ChannelMessageDAO, asyncio.StreamReader]:
    """Start a new host, put one prompt in flight, and queue a scheduled prompt behind it.

    The scheduled prompt comes from a ``system`` sender. A durable close cancels queued
    operator (user) rows but keeps rows from agents and systems (108.3 §6), so only this
    kind of row is still pending once the host has closed.

    Args:
        tmp_path (Path): Pytest-owned root for the project folder.
        frames (FrameSink): Frame sink for the host.
        lease_store (SessionOwnershipLeaseStore): Lease store over the per-test history root.
        sender_gateway (ChannelGateway): Gateway the test sends through.
        desktop_user (ParticipantDAO): The operator that sends the in-flight prompt.

    Returns:
        tuple[SessionHost, str, ChannelMessageDAO, asyncio.StreamReader]: The started host, its
            session id, the queued scheduled prompt, and the host's stdin reader.
    """
    project: Path = _project_dir(tmp_path=tmp_path)
    held_model: HeldChatModel = HeldChatModel(responses=[], call_started=asyncio.Event())
    host: SessionHost = _host(
        workdir=project,
        resume_session_id=None,
        builder=FauxSessionBuilder(model=held_model),
        frames=frames,
        lease_store=lease_store,
    )
    ready: HostReadyFrameDAO = await host.start()
    session_id: str = ready.session_id
    await _send_prompt(
        gateway=sender_gateway,
        sender=desktop_user,
        recipient_session_id=session_id,
        text="held prompt",
    )
    async with asyncio.timeout(WAIT_SECONDS):
        await held_model.call_started.wait()
    scheduler_channel: ChannelDAO = await sender_gateway.register_channel(
        kind="scheduler", name="scheduler@test"
    )
    scheduled_sender: ParticipantDAO = await sender_gateway.register_system(
        channel_id=scheduler_channel.id,
        name="scheduler",
        external_ref="schedule-test",
    )
    queued: ChannelMessageDAO = await _send_prompt(
        gateway=sender_gateway,
        sender=scheduled_sender,
        recipient_session_id=session_id,
        text="scheduled prompt",
    )
    stored_queued: Optional[ChannelMessageDAO] = await sender_gateway.find_message(message_id=queued.id)
    assert stored_queued is not None and stored_queued.accepted_at is None
    return host, session_id, queued, asyncio.StreamReader()


async def _shut_down_mid_run(
    *,
    tmp_path: Path,
    frames: FrameSink,
    lease_store: SessionOwnershipLeaseStore,
    sender_gateway: ChannelGateway,
    desktop_user: ParticipantDAO,
    stop_with_eof: bool,
) -> tuple[str, ChannelMessageDAO]:
    """Stop a host while one run is in flight and one prompt is queued behind it.

    Args:
        tmp_path (Path): Pytest-owned root.
        frames (FrameSink): Frame sink for the host.
        lease_store (SessionOwnershipLeaseStore): Lease store over the per-test history root.
        sender_gateway (ChannelGateway): Gateway the test sends through.
        desktop_user (ParticipantDAO): The operator that sends the in-flight prompt.
        stop_with_eof (bool): ``True`` closes stdin; ``False`` sends a ``shutdown`` frame.

    Returns:
        tuple[str, ChannelMessageDAO]: The session id and the queued prompt row.
    """
    host, session_id, queued, reader = await _start_host_running_a_held_prompt(
        tmp_path=tmp_path,
        frames=frames,
        lease_store=lease_store,
        sender_gateway=sender_gateway,
        desktop_user=desktop_user,
    )
    serve: asyncio.Task[str] = asyncio.create_task(host.serve_until_shutdown(reader=reader))
    if stop_with_eof:
        reader.feed_eof()
    else:
        reader.feed_data(_control_line(frame="shutdown"))
    async with asyncio.timeout(WAIT_SECONDS):
        reason: str = await serve
    assert reason == ("stdin_closed" if stop_with_eof else "shutdown_requested")
    return session_id, queued


class TestSessionHostJourney:
    """A new, resumed, refused, stopped and handed-over session host."""

    async def test_new_session_becomes_live(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
    ) -> None:
        """A new host on an empty folder reports ready, owns the session as desktop, and opens its agent."""
        project: Path = _project_dir(tmp_path=tmp_path)
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=None,
            builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
            frames=frames,
            lease_store=lease_store,
        )

        ready: HostReadyFrameDAO = await host.start()
        try:
            owner_file: dict[str, Any] = json.loads(
                _lease_file(session_id=ready.session_id).read_text(encoding="utf-8")
            )
            open_agent_ids: set[UUID] = {
                agent.id for agent in await sender_gateway.list_agents(open_only=True)
            }
        finally:
            await host.shutdown(reason="shutdown_requested")

        assert [frame["frame"] for frame in frames.frames()] == ["ready", "stopped"]
        assert frames.frames()[0]["session_id"] == ready.session_id
        assert owner_file["owner_kind"] == "desktop"
        assert owner_file["owner_id"] == ready.owner_id
        assert channel_participant_id_for_session(session_id=ready.session_id) in open_agent_ids

    async def test_compact_command_runs_once_at_the_bound_session_owner(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """A repeated compact command executes once and returns the cached result by command id."""
        project: Path = _project_dir(tmp_path=tmp_path)
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=None,
            builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
            frames=frames,
            lease_store=lease_store,
        )
        await host.start()
        reader: asyncio.StreamReader = asyncio.StreamReader()
        serve: asyncio.Task[str] = asyncio.create_task(host.serve_until_shutdown(reader=reader))
        reader.feed_data(_control_line(frame="command", command_id="compact-1", command="compact"))
        reader.feed_data(_control_line(frame="command", command_id="compact-1", command="compact"))
        reader.feed_data(_control_line(frame="shutdown"))

        reason: str = await asyncio.wait_for(serve, timeout=WAIT_SECONDS)

        command_frames: list[dict[str, Any]] = [
            frame for frame in frames.frames() if frame["frame"] == "command_result"
        ]
        assert reason == "shutdown_requested"
        assert command_frames == [
            {
                "protocol_version": 1,
                "frame": "command_result",
                "command_id": "compact-1",
                "command": "compact",
                "outcome": "completed",
                "message": "Nothing to compact.",
            },
            {
                "protocol_version": 1,
                "frame": "command_result",
                "command_id": "compact-1",
                "command": "compact",
                "outcome": "completed",
                "message": "Nothing to compact.",
            },
        ]

    async def test_host_runs_queued_prompt(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
        desktop_user: ParticipantDAO,
    ) -> None:
        """A prompt queued through the gateway runs in the host and is answered with a reply row."""
        project: Path = _project_dir(tmp_path=tmp_path)
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=None,
            builder=FauxSessionBuilder(model=FauxChatModel(responses=[AIMessage(content="hello back")])),
            frames=frames,
            lease_store=lease_store,
        )
        ready: HostReadyFrameDAO = await host.start()
        try:
            request: ChannelMessageDAO = await _send_prompt(
                gateway=sender_gateway,
                sender=desktop_user,
                recipient_session_id=ready.session_id,
                text="hello",
            )
            reply: ChannelMessageDAO = await _wait_for_reply(
                gateway=sender_gateway, recipient_id=desktop_user.id, request=request
            )
        finally:
            await host.shutdown(reason="shutdown_requested")

        events: list[SessionHistoryEventDAO] = await _history(session_id=ready.session_id)
        user_message: SessionHistoryEventDAO = _user_message_for(
            events=events, channel_message_id=str(request.id)
        )
        assistant_texts: list[str] = [
            str(event.payload.content) for event in events if event.kind == "assistant_message"
        ]
        assert user_message.payload.content == "hello"
        assert "hello back" in assistant_texts
        assert "run_completed" in [event.kind for event in events]
        assert reply.message_contents == "hello back"

    async def test_host_names_a_new_session_after_its_first_answer(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
        desktop_user: ParticipantDAO,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """113.a.2.7 A5: after the first completed run the host stores a topic in ``session.json``."""
        monkeypatch.setenv("SLO_TOPIC_NAMING", "on")
        project: Path = _project_dir(tmp_path=tmp_path)
        model: FauxChatModel = FauxChatModel(
            # The streamed run pops one completed response and one chunk script; the one-shot
            # topic call then pops the next completed response.
            responses=[AIMessage(content="hello back"), AIMessage(content="Greeting the assistant")],
            chunk_scripts=[[AIMessageChunk(content="hello back")]],
        )
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=None,
            builder=FauxSessionBuilder(model=model),
            frames=frames,
            lease_store=lease_store,
        )
        ready: HostReadyFrameDAO = await host.start()
        try:
            request: ChannelMessageDAO = await _send_prompt(
                gateway=sender_gateway,
                sender=desktop_user,
                recipient_session_id=ready.session_id,
                text="hello",
            )
            await _wait_for_reply(gateway=sender_gateway, recipient_id=desktop_user.id, request=request)
            store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore()
            async with asyncio.timeout(WAIT_SECONDS):
                while (await store.read_metadata(session_id=ready.session_id)).topic_name is None:
                    await asyncio.sleep(0.02)
        finally:
            await host.shutdown(reason="shutdown_requested")

        metadata = await FilesystemSessionHistoryStore().read_metadata(session_id=ready.session_id)
        assert metadata.topic_name == "Greeting the assistant"
        assert metadata.session_name is None
        assert (metadata.session_role, metadata.parent_session_id) == ("primary", None)

    async def test_host_runs_a_desktop_slash_command_without_calling_the_model(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
        desktop_user: ParticipantDAO,
    ) -> None:
        """A1/A8: ``/compact`` and ``/nope`` from the desktop are records and replies; the model never sees them."""
        model: RecordingChatModel = RecordingChatModel(responses=[AIMessage(content="never used")])
        host: SessionHost = _host(
            workdir=_project_dir(tmp_path=tmp_path),
            resume_session_id=None,
            builder=FauxSessionBuilder(model=model),
            frames=frames,
            lease_store=lease_store,
        )
        ready: HostReadyFrameDAO = await host.start()
        try:
            compact: ChannelMessageDAO = await _send_prompt(
                gateway=sender_gateway,
                sender=desktop_user,
                recipient_session_id=ready.session_id,
                text="/compact",
            )
            compact_reply: ChannelMessageDAO = await _wait_for_reply(
                gateway=sender_gateway, recipient_id=desktop_user.id, request=compact
            )
            unknown: ChannelMessageDAO = await _send_prompt(
                gateway=sender_gateway,
                sender=desktop_user,
                recipient_session_id=ready.session_id,
                text="/nope",
            )
            unknown_reply: ChannelMessageDAO = await _wait_for_reply(
                gateway=sender_gateway, recipient_id=desktop_user.id, request=unknown
            )
        finally:
            await host.shutdown(reason="shutdown_requested")

        records: list[SessionHistoryEventDAO] = [
            event for event in await _history(session_id=ready.session_id) if event.kind == "slash_command"
        ]
        assert model.call_log.calls == []
        assert [record.payload.content for record in records] == ["/compact", "/nope"]
        assert [record.payload.metadata["command_status"] for record in records] == ["completed", "refused"]
        assert compact_reply.message_contents == records[0].payload.message
        assert unknown_reply.message_contents == "unknown command: /nope"

    async def test_resume_continues_history(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
        desktop_user: ParticipantDAO,
    ) -> None:
        """A resumed host sends the earlier turns to the model and appends its turn after them."""
        project: Path = _project_dir(tmp_path=tmp_path)
        session_id: str = str(uuid4())
        seeding_session: SloAgentSession = SloAgentSession(
            agent=SloAgent(
                llm=FauxChatModel(
                    responses=[AIMessage(content="first answer"), AIMessage(content="second answer")]
                ),
                cwd=str(project),
                tools=[],
            ),
            workdir=project,
            session_id=session_id,
            history_store=FilesystemSessionHistoryStore(),
            enable_history=True,
        )
        async for _event in seeding_session.invoke(text="first question"):
            pass
        async for _event in seeding_session.invoke(text="second question"):
            pass
        earlier_sequences: list[int] = [event.sequence for event in await _history(session_id=session_id)]

        call_log: CallLog = CallLog()
        model: RecordingChatModel = RecordingChatModel(
            responses=[AIMessage(content="third answer")], call_log=call_log
        )
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=session_id,
            builder=FauxSessionBuilder(model=model),
            frames=frames,
            lease_store=lease_store,
        )
        ready: HostReadyFrameDAO = await host.start()
        try:
            request: ChannelMessageDAO = await _send_prompt(
                gateway=sender_gateway,
                sender=desktop_user,
                recipient_session_id=session_id,
                text="third question",
            )
            await _wait_for_reply(gateway=sender_gateway, recipient_id=desktop_user.id, request=request)
        finally:
            await host.shutdown(reason="shutdown_requested")

        events: list[SessionHistoryEventDAO] = await _history(session_id=session_id)
        new_turn_sequences: list[int] = [
            event.sequence for event in events if event.sequence > max(earlier_sequences)
        ]
        prompt_texts_sent_to_model: str = "\n".join(call_log.calls[-1])
        assert ready.session_id == session_id
        assert "first question" in prompt_texts_sent_to_model
        assert "second question" in prompt_texts_sent_to_model
        assert "third question" in prompt_texts_sent_to_model
        assert new_turn_sequences and min(new_turn_sequences) == max(earlier_sequences) + 1

    async def test_refuses_owned_session(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """A session another window owns is refused with owned_elsewhere and exit code 3."""
        project: Path = _project_dir(tmp_path=tmp_path)
        session_id: str = str(uuid4())
        await FilesystemSessionHistoryStore().ensure_session(
            session_id=session_id, workdir=project, model_name="model-x"
        )
        await lease_store.acquire(
            session_id=session_id,
            owner_id=SessionOwnershipLeaseStore.default_owner_id(),
            ttl_seconds=30.0,
            owner_kind="tui",
        )
        lease_path: Path = _lease_file(session_id=session_id)
        lease_bytes_before: bytes = lease_path.read_bytes()
        builder: FauxSessionBuilder = FauxSessionBuilder(model=FauxChatModel(responses=[]))
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=session_id,
            builder=builder,
            frames=frames,
            lease_store=lease_store,
        )

        exit_code: int = await run_session_host(host=host, reader=asyncio.StreamReader())

        assert exit_code == EXIT_OWNED_ELSEWHERE
        assert frames.frames() == [
            {"protocol_version": 1, "frame": "owned_elsewhere", "session_id": session_id}
        ]
        assert lease_path.read_bytes() == lease_bytes_before
        assert builder.sessions[0].channel_poller is None

    async def test_shutdown_releases_and_keeps_queue(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
        desktop_user: ParticipantDAO,
    ) -> None:
        """A shutdown during a run records run_aborted, releases the lease, and keeps the queued prompt."""
        session_id, queued = await _shut_down_mid_run(
            tmp_path=tmp_path,
            frames=frames,
            lease_store=lease_store,
            sender_gateway=sender_gateway,
            desktop_user=desktop_user,
            stop_with_eof=False,
        )

        events: list[SessionHistoryEventDAO] = await _history(session_id=session_id)
        stored_queued: Optional[ChannelMessageDAO] = await sender_gateway.find_message(message_id=queued.id)
        assert "run_aborted" in [event.kind for event in events]
        assert "run_completed" not in [event.kind for event in events]
        assert await lease_store.read(session_id=session_id) is None
        assert frames.frames()[-1] == {
            "protocol_version": 1,
            "frame": "stopped",
            "reason": "shutdown_requested",
        }
        assert stored_queued is not None
        assert stored_queued.accepted_at is None and stored_queued.cancelled_at is None

    async def test_stdin_eof_stops_host(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
        desktop_user: ParticipantDAO,
    ) -> None:
        """Closing stdin mid-run stops the host as a shutdown frame does, with reason stdin_closed."""
        session_id, queued = await _shut_down_mid_run(
            tmp_path=tmp_path,
            frames=frames,
            lease_store=lease_store,
            sender_gateway=sender_gateway,
            desktop_user=desktop_user,
            stop_with_eof=True,
        )

        events: list[SessionHistoryEventDAO] = await _history(session_id=session_id)
        stored_queued: Optional[ChannelMessageDAO] = await sender_gateway.find_message(message_id=queued.id)
        assert "run_aborted" in [event.kind for event in events]
        assert await lease_store.read(session_id=session_id) is None
        assert frames.frames()[-1] == {"protocol_version": 1, "frame": "stopped", "reason": "stdin_closed"}
        assert stored_queued is not None and stored_queued.accepted_at is None

    async def test_next_owner_runs_leftover_prompt(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
        desktop_user: ParticipantDAO,
    ) -> None:
        """After the host stops, the next owner acquires the session and runs the prompt it left queued."""
        project: Path = _project_dir(tmp_path=tmp_path)
        session_id, queued = await _shut_down_mid_run(
            tmp_path=tmp_path,
            frames=frames,
            lease_store=lease_store,
            sender_gateway=sender_gateway,
            desktop_user=desktop_user,
            stop_with_eof=False,
        )

        second_owner_lease = await lease_store.acquire(
            session_id=session_id,
            owner_id=SessionOwnershipLeaseStore.default_owner_id(),
            ttl_seconds=30.0,
            owner_kind="tui",
        )
        second_session: SloAgentSession = SloAgentSession(
            agent=SloAgent(
                llm=FauxChatModel(responses=[AIMessage(content="leftover answer")]),
                cwd=str(project),
                tools=[],
            ),
            workdir=project,
            session_id=session_id,
            history_store=FilesystemSessionHistoryStore(),
            enable_history=True,
        )
        await second_session.start_channel_delivery(
            gateway=sender_gateway,
            runner=HostTurnRunner(session=second_session),
            durable_inbox=True,
        )
        try:
            reply: ChannelMessageDAO = await _wait_for_reply(
                gateway=sender_gateway, recipient_id=queued.sender_id, request=queued
            )
        finally:
            await second_session.stop_channel_delivery(reason="session_closed")
            await lease_store.release(session_id=session_id, owner_id=second_owner_lease.owner_id)

        accepted: Optional[ChannelMessageDAO] = await sender_gateway.find_message(message_id=queued.id)
        events: list[SessionHistoryEventDAO] = await _history(session_id=session_id)
        assert accepted is not None and accepted.accepted_at is not None
        assert reply.message_contents == "leftover answer"
        assert _user_message_for(events=events, channel_message_id=str(queued.id)).payload.content == (
            "scheduled prompt"
        )

    async def test_unknown_resume_reference_fails_before_building_a_session(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """A resume id that resolves to no session fails with session_not_found and builds nothing."""
        project: Path = _project_dir(tmp_path=tmp_path)
        builder: FauxSessionBuilder = FauxSessionBuilder(model=FauxChatModel(responses=[]))
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=str(uuid4()),
            builder=builder,
            frames=frames,
            lease_store=lease_store,
        )

        outcome = await host.start()

        assert frames.frames() == [
            {
                "protocol_version": 1,
                "frame": "failed",
                "code": "session_not_found",
                "message": outcome.message,
            }
        ]
        assert builder.sessions == []
        assert list(FilesystemSessionHistoryStore().root.glob("*/owner.json")) == []

    async def test_failed_session_build_writes_session_build_failed_without_a_lease(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """A session builder that raises reports session_build_failed and leaves no lease behind."""

        def failing_builder(config: SessionConfigDAO) -> SloAgentSession:
            """Refuse to build, as an unprepared model route does.

            Args:
                config (SessionConfigDAO): Config the host built; unused.

            Raises:
                RuntimeError: Always.
            """
            raise RuntimeError("model route is not prepared")

        host: SessionHost = SessionHost(
            config_builder=build_host_session_config,
            workdir=_project_dir(tmp_path=tmp_path),
            resume_session_id=None,
            lease_store=lease_store,
            session_builder=failing_builder,
            frame_writer=frames.host_frame_writer(),
        )

        exit_code: int = await run_session_host(host=host, reader=asyncio.StreamReader())

        assert exit_code == EXIT_FAILED
        frame: dict[str, Any] = frames.frames()[0]
        assert frame["code"] == "session_build_failed"
        assert "model route is not prepared" not in frame["message"]
        assert list(FilesystemSessionHistoryStore().root.glob("*/owner.json")) == []

    async def test_new_session_has_history_metadata_and_is_live_before_any_prompt(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
        sender_gateway: ChannelGateway,
    ) -> None:
        """Before ready, a new session is on disk and the desktop finder lists it as a live desktop session."""
        project: Path = _project_dir(tmp_path=tmp_path)
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=None,
            builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
            frames=frames,
            lease_store=lease_store,
        )

        ready: HostReadyFrameDAO = await host.start()
        try:
            metadata = await FilesystemSessionHistoryStore().read_metadata(session_id=ready.session_id)
            summary: Optional[LocalSessionSummaryDAO] = await _live_session_finder(
                lease_store=lease_store, gateway=sender_gateway
            ).find_live_session(session_id=ready.session_id)
        finally:
            await host.shutdown(reason="shutdown_requested")

        assert metadata.session_id == ready.session_id
        assert summary is not None
        assert (summary.availability, summary.owner_kind) == ("live", "desktop")

    async def test_resumed_host_builds_the_session_with_the_saved_model(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """A resumed session is built with the model its history recorded, not the default model."""
        project: Path = _project_dir(tmp_path=tmp_path)
        saved_model_name: str = "openrouter:saved-model-for-resume"
        session_id: str = str(uuid4())
        await FilesystemSessionHistoryStore().ensure_session(
            session_id=session_id, workdir=project, model_name=saved_model_name
        )
        builder: FauxSessionBuilder = FauxSessionBuilder(model=FauxChatModel(responses=[]))
        host: SessionHost = _host(
            workdir=project,
            resume_session_id=session_id,
            builder=builder,
            frames=frames,
            lease_store=lease_store,
        )

        ready: HostReadyFrameDAO = await host.start()
        await host.shutdown(reason="shutdown_requested")

        assert ready.session_id == session_id
        assert [config.model_name for config in builder.configs] == [saved_model_name]

    async def test_shutdown_waits_for_a_renewal_in_flight_and_leaves_no_lease_behind(
        self,
        tmp_path: Path,
        frames: FrameSink,
    ) -> None:
        """Shutdown awaits a renewal that is blocked mid-write instead of cancelling it, so no lease is written back."""
        store: RenewalProbeLeaseStore = RenewalProbeLeaseStore(
            history_root=FilesystemSessionHistoryStore().root
        )
        host: SessionHost = SessionHost(
            config_builder=build_host_session_config,
            workdir=_project_dir(tmp_path=tmp_path),
            resume_session_id=None,
            lease_store=store,
            session_builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
            frame_writer=frames.host_frame_writer(),
            heartbeat_seconds=RACE_HEARTBEAT_SECONDS,
        )
        ready: HostReadyFrameDAO = await host.start()
        session_dir: Path = FilesystemSessionHistoryStore().root / ready.session_id
        # Every renewal now blocks inside its worker thread, on the lock this test holds.
        with _held_session_lock(session_dir=session_dir):
            await asyncio.sleep(RACE_HEARTBEAT_SECONDS * 5)
            stopping: asyncio.Task[None] = asyncio.create_task(host.shutdown(reason="shutdown_requested"))
            await asyncio.sleep(RACE_HEARTBEAT_SECONDS * 5)
        async with asyncio.timeout(WAIT_SECONDS):
            await stopping

        assert store.cancelled_renewals == 0
        assert not _lease_file(session_id=ready.session_id).exists()

    async def test_two_failed_renewals_in_a_row_stop_the_host_as_lease_lost(
        self,
        tmp_path: Path,
        frames: FrameSink,
    ) -> None:
        """Transient renewal failures stop the host with lease_lost on the second one, and keep its participant open."""
        store: RenewalProbeLeaseStore = RenewalProbeLeaseStore(
            history_root=FilesystemSessionHistoryStore().root,
            failing_renewals=RENEWALS_ALWAYS_FAIL,
        )
        gateway_probe: ChannelGateway = ChannelGateway.at_default_path()
        await gateway_probe.open()
        try:
            host: SessionHost = SessionHost(
                config_builder=build_host_session_config,
                workdir=_project_dir(tmp_path=tmp_path),
                resume_session_id=None,
                lease_store=store,
                session_builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
                frame_writer=frames.host_frame_writer(),
                heartbeat_seconds=RACE_HEARTBEAT_SECONDS,
            )
            ready: HostReadyFrameDAO = await host.start()
            participant_id: UUID = channel_participant_id_for_session(session_id=ready.session_id)
            async with asyncio.timeout(WAIT_SECONDS):
                while frames.frames()[-1]["frame"] != "stopped":
                    await asyncio.sleep(0.01)
            open_agent_ids: set[UUID] = {
                agent.id for agent in await gateway_probe.list_agents(open_only=True)
            }
        finally:
            await gateway_probe.close()

        assert frames.frames()[-1] == {"protocol_version": 1, "frame": "stopped", "reason": "lease_lost"}
        assert store.renew_calls == LEASE_RENEWAL_FAILURE_LIMIT
        assert participant_id in open_agent_ids

    async def test_lease_lost_while_the_queue_starts_stops_the_host_last_and_leaves_no_poller(
        self,
        tmp_path: Path,
        frames: FrameSink,
    ) -> None:
        """A lease lost while the poller is still starting ends with ``stopped`` and no poller left running."""
        store: RenewalProbeLeaseStore = RenewalProbeLeaseStore(
            history_root=FilesystemSessionHistoryStore().root,
            failing_renewals=RENEWALS_ALWAYS_FAIL,
        )
        gateway: HeldRegistrationGateway = HeldRegistrationGateway(
            repository=ChannelRepository(db_path=ChannelGateway.default_channels_dir() / "channels.db")
        )
        builder: FauxSessionBuilder = FauxSessionBuilder(model=FauxChatModel(responses=[]))
        host: SessionHost = SessionHost(
            config_builder=build_host_session_config,
            workdir=_project_dir(tmp_path=tmp_path),
            resume_session_id=None,
            lease_store=store,
            gateway_factory=lambda: gateway,
            session_builder=builder,
            frame_writer=frames.host_frame_writer(),
            heartbeat_seconds=RACE_HEARTBEAT_SECONDS,
        )
        gateway_probe: ChannelGateway = ChannelGateway.at_default_path()
        await gateway_probe.open()
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                start: asyncio.Task[Any] = asyncio.create_task(host.start())
                await gateway.registration_entered.wait()
                await store.failure_limit_reached.wait()
                gateway.release_registration.set()
                await start
                reason: str = await host.serve_until_shutdown(reader=asyncio.StreamReader())
            open_agent_ids: set[UUID] = {
                agent.id for agent in await gateway_probe.list_agents(open_only=True)
            }
        finally:
            await gateway_probe.close()

        session: SloAgentSession = builder.sessions[0]
        assert [frame["frame"] for frame in frames.frames()] == ["ready", "stopped"]
        assert frames.frames()[-1]["reason"] == "lease_lost"
        assert reason == "lease_lost"
        assert session.channel_poller is None
        assert channel_participant_id_for_session(session_id=session.session_id) in open_agent_ids

    async def test_one_failed_renewal_does_not_stop_the_host(
        self,
        tmp_path: Path,
        frames: FrameSink,
    ) -> None:
        """A single failed renewal is counted and forgiven by the next successful one."""
        store: RenewalProbeLeaseStore = RenewalProbeLeaseStore(
            history_root=FilesystemSessionHistoryStore().root,
            failing_renewals=1,
        )
        host: SessionHost = SessionHost(
            config_builder=build_host_session_config,
            workdir=_project_dir(tmp_path=tmp_path),
            resume_session_id=None,
            lease_store=store,
            session_builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
            frame_writer=frames.host_frame_writer(),
            heartbeat_seconds=RACE_HEARTBEAT_SECONDS,
        )
        await host.start()
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                while store.renew_calls < LEASE_RENEWAL_FAILURE_LIMIT + 1:
                    await asyncio.sleep(0.01)
            frames_while_running: list[str] = [frame["frame"] for frame in frames.frames()]
        finally:
            await host.shutdown(reason="shutdown_requested")

        assert frames_while_running == ["ready"]

    async def test_owned_elsewhere_renewal_stops_the_host_at_once_and_keeps_the_participant_open(
        self,
        tmp_path: Path,
        frames: FrameSink,
    ) -> None:
        """A renewal refused as owned elsewhere stops the host on that renewal, without closing the new owner's queue."""
        store: RenewalProbeLeaseStore = RenewalProbeLeaseStore(
            history_root=FilesystemSessionHistoryStore().root
        )
        gateway_probe: ChannelGateway = ChannelGateway.at_default_path()
        await gateway_probe.open()
        try:
            host: SessionHost = SessionHost(
                config_builder=build_host_session_config,
                workdir=_project_dir(tmp_path=tmp_path),
                resume_session_id=None,
                lease_store=store,
                session_builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
                frame_writer=frames.host_frame_writer(),
                heartbeat_seconds=RACE_HEARTBEAT_SECONDS,
            )
            ready: HostReadyFrameDAO = await host.start()
            session_dir: Path = FilesystemSessionHistoryStore().root / ready.session_id
            with _held_session_lock(session_dir=session_dir):
                _lease_file(session_id=ready.session_id).write_text(
                    _foreign_lease_json(session_id=ready.session_id), encoding="utf-8"
                )
            async with asyncio.timeout(WAIT_SECONDS):
                while frames.frames()[-1]["frame"] != "stopped":
                    await asyncio.sleep(0.01)
            renewals_at_stop: int = store.renew_calls
            await asyncio.sleep(RACE_HEARTBEAT_SECONDS * 5)
            participant_id: UUID = channel_participant_id_for_session(session_id=ready.session_id)
            open_agent_ids: set[UUID] = {
                agent.id for agent in await gateway_probe.list_agents(open_only=True)
            }
            foreign_lease: Optional[SessionOwnershipLeaseDAO] = await store.read(session_id=ready.session_id)
        finally:
            await gateway_probe.close()

        assert frames.frames()[-1] == {"protocol_version": 1, "frame": "stopped", "reason": "lease_lost"}
        assert store.refused_renewals == 1
        assert store.renew_calls == renewals_at_stop
        assert participant_id in open_agent_ids
        assert foreign_lease is not None and foreign_lease.owner_id == "tui-foreign-window"

    async def test_channel_unavailable_releases_the_lease_and_closes_the_gateway(
        self,
        tmp_path: Path,
        frames: FrameSink,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """A queue that cannot open reports channel_unavailable, releases the claim, and closes its gateway."""
        opened_gateways: list[UnopenableGateway] = []

        def unopenable_gateway() -> ChannelGateway:
            """Build a gateway whose database refuses to open, and keep it for inspection.

            Returns:
                ChannelGateway: The unopenable gateway.
            """
            gateway: UnopenableGateway = UnopenableGateway(
                repository=ChannelRepository(db_path=ChannelGateway.default_channels_dir() / "channels.db")
            )
            opened_gateways.append(gateway)
            return gateway

        host: SessionHost = SessionHost(
            config_builder=build_host_session_config,
            workdir=_project_dir(tmp_path=tmp_path),
            resume_session_id=None,
            lease_store=lease_store,
            gateway_factory=unopenable_gateway,
            session_builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
            frame_writer=frames.host_frame_writer(),
        )

        exit_code: int = await run_session_host(host=host, reader=asyncio.StreamReader())

        assert exit_code == EXIT_FAILED
        assert frames.frames()[0]["code"] == "channel_unavailable"
        assert list(FilesystemSessionHistoryStore().root.glob("*/owner.json")) == []
        assert [gateway.close_calls for gateway in opened_gateways] == [1]

    async def test_failed_ready_write_undoes_the_start_and_reraises(
        self,
        tmp_path: Path,
        lease_store: SessionOwnershipLeaseStore,
    ) -> None:
        """If ready cannot be written, the started queue, lease and gateway are undone before the error leaves."""
        opened_gateways: list[RecordingCloseGateway] = []

        def recording_gateway() -> ChannelGateway:
            """Build a real gateway over the per-test database and keep it for inspection.

            Returns:
                ChannelGateway: The recording gateway.
            """
            gateway: RecordingCloseGateway = RecordingCloseGateway(
                repository=ChannelRepository(db_path=ChannelGateway.default_channels_dir() / "channels.db")
            )
            opened_gateways.append(gateway)
            return gateway

        read_end, write_end = os.pipe()
        os.close(read_end)  # every write to write_end now fails with EPIPE
        try:
            host: SessionHost = SessionHost(
                config_builder=build_host_session_config,
                workdir=_project_dir(tmp_path=tmp_path),
                resume_session_id=None,
                lease_store=lease_store,
                gateway_factory=recording_gateway,
                session_builder=FauxSessionBuilder(model=FauxChatModel(responses=[])),
                frame_writer=HostFrameWriter(
                    frame_writer=FrameWriter(descriptor=write_end, max_line_bytes=HOST_FRAME_MAX_BYTES)
                ),
            )
            with pytest.raises(OSError):
                await host.start()
        finally:
            os.close(write_end)

        assert list(FilesystemSessionHistoryStore().root.glob("*/owner.json")) == []
        assert [gateway.close_calls for gateway in opened_gateways] == [1]


class TestSessionHostBoundaries:
    """Layering and signature rules the host must keep (113.a.2.4 §7.3)."""

    def test_session_host_modules_import_neither_the_desktop_helper_nor_the_cli(self) -> None:
        """No module of the agents-layer host imports src.cli or src.desktop, not even inside a function."""
        package_dir: Path = SLO_ROOT / "src" / "agents" / "slo_agent" / "session_host"
        forbidden_prefixes: tuple[str, ...] = ("src.cli", "src.desktop")
        offending: list[str] = []
        for module_path in sorted(package_dir.glob("*.py")):
            for node in ast.walk(ast.parse(module_path.read_text(encoding="utf-8"))):
                imported: list[str] = []
                if isinstance(node, ast.Import):
                    imported = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module is not None:
                    imported = [node.module]
                offending.extend(
                    f"{module_path.name} imports {name}"
                    for name in imported
                    if name.startswith(forbidden_prefixes)
                )

        assert offending == []

    def test_build_strict_session_takes_its_config_by_keyword(self) -> None:
        """The strict build's config is keyword-only, so a positional call cannot swap it with another argument."""
        parameter: inspect.Parameter = inspect.signature(build_strict_session).parameters["config"]

        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


async def test_cli_session_host_stops_on_sigterm_with_reason_signal(tmp_path: Path) -> None:
    """SIGTERM on a ready ``slo session-host`` stops it with reason signal, releases the lease, exits 0."""
    project: Path = _project_dir(tmp_path=tmp_path)
    environment: dict[str, str] = {**os.environ, "PYTHONPATH": str(SLO_ROOT)}
    with (tmp_path / "session-host.stderr").open("wb") as stderr_file:
        process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "src.cli",
            "session-host",
            "--workdir",
            str(project),
            cwd=str(SLO_ROOT),
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr_file,
        )
        try:
            ready_line: bytes = await asyncio.wait_for(process.stdout.readline(), timeout=WAIT_SECONDS)
            # The SIGTERM handler is installed right after ``ready``. The desktop only sends SIGTERM
            # after an unanswered shutdown frame, so this wait gives the host that same margin.
            await asyncio.sleep(0.5)
            process.send_signal(signal.SIGTERM)
            # stdin stays open: closing it would make the host stop with stdin_closed instead.
            remaining: bytes = await asyncio.wait_for(process.stdout.read(), timeout=WAIT_SECONDS)
            await asyncio.wait_for(process.wait(), timeout=WAIT_SECONDS)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    stopped_frames: list[dict[str, Any]] = [json.loads(line) for line in remaining.splitlines() if line]

    assert json.loads(ready_line)["frame"] == "ready"
    assert stopped_frames == [{"protocol_version": 1, "frame": "stopped", "reason": "signal"}]
    assert process.returncode == 0
    assert list(FilesystemSessionHistoryStore().root.glob("*/owner.json")) == []


async def test_cli_rejects_missing_workdir(tmp_path: Path) -> None:
    """``slo session-host`` on a missing folder reports workdir_invalid, exits 1 and writes no lease."""
    missing: Path = tmp_path / "missing"
    stderr_path: Path = tmp_path / "session-host.stderr"
    environment: dict[str, str] = {**os.environ, "PYTHONPATH": str(SLO_ROOT)}
    with stderr_path.open("wb") as stderr_file:
        process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "src.cli",
            "session-host",
            "--workdir",
            str(missing),
            cwd=str(SLO_ROOT),
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr_file,
        )
        stdout_bytes, _stderr = await asyncio.wait_for(process.communicate(input=b""), timeout=WAIT_SECONDS)
    frame_objects: list[dict[str, Any]] = [json.loads(line) for line in stdout_bytes.splitlines() if line]

    assert process.returncode == 1
    assert [frame["frame"] for frame in frame_objects] == ["failed"]
    assert frame_objects[0]["code"] == "workdir_invalid"
    assert list(FilesystemSessionHistoryStore().root.glob("*/owner.json")) == []


def test_host_enters_its_project_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The host runs its tools in ``--workdir``, whatever folder the desktop started it from."""
    project: Path = _project_dir(tmp_path=tmp_path)
    monkeypatch.chdir(tmp_path)

    enter_project_folder(workdir=project)

    assert Path.cwd() == project.resolve()


def test_host_stays_put_when_its_project_folder_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing ``--workdir`` leaves the folder unchanged, so ``host.start`` can report workdir_invalid."""
    monkeypatch.chdir(tmp_path)

    enter_project_folder(workdir=tmp_path / "missing")

    assert Path.cwd() == tmp_path.resolve()
