"""Shared fixtures for the desktop helper tests (113.a.2.1 §9).

Every test uses the per-test ``SLO_HOME`` from the root conftest, real lease files,
a real ``channels.db`` and a real ``events.jsonl``. The journey tests talk to a real
``slo desktop-helper`` subprocess over pipes; no collaborator is patched.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

import pytest

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.sessions.finder import LiveSessionFinder

JsonFrame = dict[str, Any]
"""One JSON object read from the helper's stdout; the wire boundary, so values stay untyped."""

SLO_ROOT: Path = Path(__file__).resolve().parents[2]
"""The Slo package root (the directory holding ``src/`` and ``tests/``)."""

HELPER_ARGV: tuple[str, ...] = (sys.executable, "-m", "src.cli", "desktop-helper")
FRAME_TIMEOUT_SECONDS: float = 15.0
PROCESS_EXIT_TIMEOUT_SECONDS: float = 60.0
"""Allow more time for process exit than for an individual protocol frame on loaded runners."""

STREAM_LIMIT_BYTES: int = 8 * 1024 * 1024
"""Asyncio stream limit for helper stdout; history pages can exceed the 64 KiB default."""


@pytest.fixture
def session_history_store(isolated_slo_home: Path) -> FilesystemSessionHistoryStore:
    """Return the real history store rooted at the per-test ``SLO_HOME``.

    Args:
        isolated_slo_home (Path): Per-test SLO_HOME from the root conftest.

    Returns:
        FilesystemSessionHistoryStore: Store at ``<SLO_HOME>/sessions/history``.
    """
    return FilesystemSessionHistoryStore(root=isolated_slo_home / "sessions" / "history")


@pytest.fixture
def lease_store(session_history_store: FilesystemSessionHistoryStore) -> SessionOwnershipLeaseStore:
    """Return the real lease store over the same history root as the history store.

    Args:
        session_history_store (FilesystemSessionHistoryStore): Store whose root holds the leases.

    Returns:
        SessionOwnershipLeaseStore: Lease store for ``owner.json`` files.
    """
    return SessionOwnershipLeaseStore(history_root=session_history_store.root)


@pytest.fixture
async def channel_gateway() -> AsyncIterator[ChannelGateway]:
    """Open the real channel gateway on the default ``$SLO_HOME/channels/channels.db``.

    The helper subprocess opens the same file through ``ChannelGateway.default()``.

    Yields:
        ChannelGateway: Open gateway for registering agent participants.
    """
    gateway: ChannelGateway = ChannelGateway.at_default_path()
    await gateway.open()
    try:
        yield gateway
    finally:
        await gateway.close()


async def register_session_metadata(
    *,
    history_store: FilesystemSessionHistoryStore,
    session_id: str,
    workdir: Path,
    session_name: Optional[str] = None,
) -> None:
    """Persist ``session.json`` for one session, optionally with a user-facing name.

    Args:
        history_store (FilesystemSessionHistoryStore): Store that owns the session directory.
        session_id (str): Canonical session id.
        workdir (Path): Project directory captured at session creation.
        session_name (Optional[str]): Name shown as the session label, when given.
    """
    await history_store.ensure_session(
        session_id=session_id,
        workdir=workdir,
        model_name="model-x",
    )
    if session_name is not None:
        await history_store.rename_session(session_id=session_id, session_name=session_name)


async def open_agent_participant(*, gateway: ChannelGateway, session_id: str) -> None:
    """Open and heartbeat one session's agent participant, as the channel poller does.

    Without a lease this is the ``headless`` signal: a ``slo run`` or workflow child is running the session.

    Args:
        gateway (ChannelGateway): Open gateway that holds the agent participant row.
        session_id (str): Canonical session id.
    """
    participant_id = channel_participant_id_for_session(session_id=session_id)
    await gateway.register_agent(
        session_id=participant_id,
        name=f"slo {session_id[:8]}",
        durable_inbox=True,
    )
    await gateway.heartbeat(participant_id=participant_id)


async def open_live_signals(
    *,
    lease_store: SessionOwnershipLeaseStore,
    gateway: ChannelGateway,
    session_id: str,
    ttl_seconds: float = 30.0,
) -> None:
    """Make a session look like a running TUI: a real lease and a fresh open agent participant.

    The lease is written by the lease store with this process's pid and hostname. The
    participant is registered and heartbeated exactly as the channel poller does it.

    Args:
        lease_store (SessionOwnershipLeaseStore): Store that writes ``owner.json``.
        gateway (ChannelGateway): Open gateway that holds the agent participant row.
        session_id (str): Canonical session id.
        ttl_seconds (float): Lease time-to-live in seconds.
    """
    await lease_store.acquire(
        session_id=session_id,
        owner_id=SessionOwnershipLeaseStore.default_owner_id(),
        ttl_seconds=ttl_seconds,
        owner_kind="tui",
    )
    await open_agent_participant(gateway=gateway, session_id=session_id)


def build_session_finder(
    *,
    history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    gateway: ChannelGateway,
) -> LiveSessionFinder:
    """Build the real finder over the real stores, reading the real clock.

    Args:
        history_store (FilesystemSessionHistoryStore): Real history store.
        lease_store (SessionOwnershipLeaseStore): Real lease store.
        gateway (ChannelGateway): Open gateway holding the agent participants.

    Returns:
        LiveSessionFinder: Finder that reports every session state.
    """
    return LiveSessionFinder(
        lease_store=lease_store,
        gateway=gateway,
        history_store=history_store,
        history_reader=SessionHistoryReader(history_store=history_store),
    )


async def append_history_event(
    *,
    history_store: FilesystemSessionHistoryStore,
    session_id: str,
    kind: HistoryEventKind,
    payload: Optional[SessionHistoryEventPayloadDAO] = None,
    turn_id: Optional[str] = "turn-1",
) -> SessionHistoryEventDAO:
    """Append one canonical event through the real store, as the session service does.

    Args:
        history_store (FilesystemSessionHistoryStore): Store that owns the session.
        session_id (str): Session the event belongs to.
        kind (HistoryEventKind): Event kind.
        payload (Optional[SessionHistoryEventPayloadDAO]): Event payload; empty when omitted.
        turn_id (Optional[str]): Turn the event belongs to.

    Returns:
        SessionHistoryEventDAO: The event as persisted, with its assigned sequence.
    """
    event: SessionHistoryEventDAO = SessionHistoryEventDAO(
        session_id=session_id,
        turn_id=turn_id,
        kind=kind,
        payload=payload if payload is not None else SessionHistoryEventPayloadDAO(),
    )
    return await history_store.append_event(event=event)


def dead_process_id() -> int:
    """Return the pid of a process that has exited and been reaped.

    Returns:
        int: A pid that no longer names a live process.
    """
    import subprocess

    child: subprocess.Popen[bytes] = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


class DesktopHelperProcess:
    """Test client for one ``slo desktop-helper`` process: JSON lines over real pipes."""

    def __init__(self, *, process: asyncio.subprocess.Process) -> None:
        """Wrap a started helper process.

        Args:
            process (asyncio.subprocess.Process): Process with piped stdin and stdout.
        """
        self._process: asyncio.subprocess.Process = process

    async def send_line(self, *, raw: bytes) -> None:
        """Write one raw line to the helper's stdin.

        Args:
            raw (bytes): Line content without its trailing newline.
        """
        assert self._process.stdin is not None
        self._process.stdin.write(raw + b"\n")
        await self._process.stdin.drain()

    async def send_request(
        self,
        *,
        operation: str,
        payload: Optional[dict[str, Any]] = None,
        request_id: Optional[str] = None,
        protocol_version: int = 1,
    ) -> str:
        """Write one request envelope and return its request id.

        Args:
            operation (str): Operation name.
            payload (Optional[dict[str, Any]]): Operation payload; empty when omitted.
            request_id (Optional[str]): Request id; a fresh UUID4 when omitted.
            protocol_version (int): Protocol version written into the envelope.

        Returns:
            str: The request id that was sent.
        """
        sent_request_id: str = request_id if request_id is not None else str(uuid4())
        envelope: dict[str, Any] = {
            "protocol_version": protocol_version,
            "request_id": sent_request_id,
            "operation": operation,
            "payload": payload if payload is not None else {},
        }
        await self.send_line(raw=json.dumps(envelope).encode("utf-8"))
        return sent_request_id

    async def read_frame(self) -> dict[str, Any]:
        """Read the next frame line from the helper's stdout.

        Returns:
            dict[str, Any]: The parsed JSON object.

        Raises:
            AssertionError: When stdout closes before a frame arrives.
        """
        assert self._process.stdout is not None
        line: bytes = await asyncio.wait_for(self._process.stdout.readline(), timeout=FRAME_TIMEOUT_SECONDS)
        assert line, "helper closed stdout before sending a frame"
        frame: dict[str, Any] = json.loads(line)
        return frame

    async def request(self, *, operation: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Send one request and return the next frame, which must be its response.

        Args:
            operation (str): Operation name.
            payload (Optional[dict[str, Any]]): Operation payload.

        Returns:
            dict[str, Any]: The response frame.
        """
        await self.send_request(operation=operation, payload=payload)
        return await self.read_frame()

    def close_stdin(self) -> None:
        """Close the helper's stdin, which the helper treats as end of requests."""
        assert self._process.stdin is not None
        self._process.stdin.close()

    def kill(self) -> None:
        """Kill the helper without letting it finish, as a crash would."""
        self._process.kill()

    async def wait(self) -> int:
        """Wait for the helper to exit and return its exit code.

        Returns:
            int: The process exit code.

        Raises:
            TimeoutError: The helper did not exit before the process exit deadline.
        """
        return await asyncio.wait_for(fut=self._process.wait(), timeout=PROCESS_EXIT_TIMEOUT_SECONDS)


@asynccontextmanager
async def desktop_helper_process(
    *,
    argv: Sequence[str],
    stderr_path: Path,
) -> AsyncIterator[DesktopHelperProcess]:
    """Start one helper process with the test environment and stop it on exit.

    Stderr is written to a file so a traceback never fills a pipe the test is not reading.

    Args:
        argv (Sequence[str]): Command line of the helper.
        stderr_path (Path): File receiving the helper's stderr.

    Yields:
        DesktopHelperProcess: Client for the running helper.
    """
    environment: dict[str, str] = {**os.environ, "PYTHONPATH": str(SLO_ROOT)}
    with stderr_path.open("wb") as stderr_file:
        process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(SLO_ROOT),
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr_file,
            limit=STREAM_LIMIT_BYTES,
        )
        try:
            yield DesktopHelperProcess(process=process)
        except Exception as error:
            with suppress(OSError):
                with stderr_path.open(mode="rb") as captured:
                    captured.seek(max(0, stderr_path.stat().st_size - 4096))
                    stderr_tail: str = captured.read(4096).decode(encoding="utf-8", errors="replace")
                error.add_note(f"Desktop helper stderr tail ({stderr_path}):\n{stderr_tail}")
            raise
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()


@pytest.fixture
async def desktop_helper(tmp_path: Path) -> AsyncIterator[DesktopHelperProcess]:
    """Run ``python -m src.cli desktop-helper`` against the per-test SLO_HOME.

    Args:
        tmp_path (Path): Pytest-owned directory receiving the helper's stderr.

    Yields:
        DesktopHelperProcess: Client for the running helper.
    """
    async with desktop_helper_process(argv=HELPER_ARGV, stderr_path=tmp_path / "helper.stderr") as helper:
        yield helper
