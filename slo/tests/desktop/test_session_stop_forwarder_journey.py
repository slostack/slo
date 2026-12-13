"""Exercise remote stop over the real helper wire protocol and launch-directory layout."""

import os
from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from tests.desktop.conftest import DesktopHelperProcess, JsonFrame, open_agent_participant, open_live_signals


def _launch_fifo(*, launch_dir: Path) -> Path:
    """Create a launch directory naming the current, live process."""
    launch_dir.mkdir(parents=True)
    (launch_dir / "pid").write_text(f"{os.getpid()}\n")
    fifo: Path = launch_dir / "stdin"
    os.mkfifo(fifo)
    return fifo


async def _stop(*, helper: DesktopHelperProcess, session_id: str) -> JsonFrame:
    """Request one stop over the real helper connection."""
    return await helper.request(operation="session_host_shutdown", payload={"session_id": session_id})


async def test_forwards_the_shutdown_frame(
    desktop_helper: DesktopHelperProcess,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> None:
    """4·A5: skip a stale matching pid and write exactly one shutdown line to the real FIFO."""
    session_id: str = str(uuid4())
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
    root: Path = Path.home() / ".slo/session-hosts"
    _launch_fifo(launch_dir=root / "a-stale")
    fd: int = os.open(_launch_fifo(launch_dir=root / "b-live"), os.O_RDWR | os.O_NONBLOCK)
    try:
        stopped: JsonFrame = await _stop(helper=desktop_helper, session_id=session_id)
        assert stopped["outcome"] == "ok", stopped
        assert stopped["payload"] == {}
        assert os.read(fd, 4096) == b'{"protocol_version":1,"frame":"shutdown"}\n'
    finally:
        os.close(fd)


async def test_stop_is_idempotent(
    desktop_helper: DesktopHelperProcess,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> None:
    """4·A6: missing live signals refuse repeat stops, without writing to a listening FIFO."""
    released_id, stopped_id, headless_id, unknown_id = (str(uuid4()) for _ in range(4))
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=released_id)
    await lease_store.release(session_id=released_id)
    await open_agent_participant(gateway=channel_gateway, session_id=headless_id)
    # An unexpired process lease without a fresh agent is still stopped.
    await lease_store.acquire(
        session_id=stopped_id, owner_id=lease_store.default_owner_id(), ttl_seconds=30, owner_kind="desktop"
    )
    fd: int = os.open(
        _launch_fifo(launch_dir=Path.home() / ".slo/session-hosts/live"), os.O_RDWR | os.O_NONBLOCK
    )
    try:
        for session_id in (released_id, stopped_id, headless_id, unknown_id):
            refused: JsonFrame = await _stop(helper=desktop_helper, session_id=session_id)
            assert refused["error"]["code"] == "session_unavailable", refused
        with pytest.raises(BlockingIOError):
            os.read(fd, 4096)
    finally:
        os.close(fd)


async def test_stale_launch_directories_are_skipped(
    desktop_helper: DesktopHelperProcess,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
) -> None:
    """4·A7: absent, readerless and unreadable launch entries all refuse without blocking."""
    session_id: str = str(uuid4())
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
    root: Path = Path.home() / ".slo/session-hosts"
    refused: JsonFrame = await _stop(helper=desktop_helper, session_id=session_id)
    assert refused["error"]["code"] == "session_unavailable", refused
    _launch_fifo(launch_dir=root / "readerless")
    (root / "unreadable" / "pid").mkdir(parents=True)
    refused = await _stop(helper=desktop_helper, session_id=session_id)
    assert refused["error"]["code"] == "session_unavailable", refused
