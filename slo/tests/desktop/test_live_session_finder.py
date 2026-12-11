"""Domain tests for ``LiveSessionFinder`` (113.a.2.1 §5.2, acceptance A2).

Real lease files, a real ``channels.db`` and a real ``session.json``. The only
injected collaborators are a stub clock (a fixed offset from real time) and, for the
dead-process case, a real pid of a process that has exited.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.history.dao import SessionHistoryEventPayloadDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseDAO, SessionOwnershipLeaseStore
from src.channels.dao import utc_now
from src.channels.gateway import ChannelGateway
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.sessions.dao import LocalSessionSummaryDAO
from src.desktop.sessions.finder import MAX_LISTED_SESSIONS, LiveSessionFinder
from tests.desktop.conftest import (
    append_history_event,
    dead_process_id,
    open_live_signals,
    register_session_metadata,
)


def build_finder(
    *,
    history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    gateway: ChannelGateway,
    clock_offset_seconds: float = 0.0,
) -> LiveSessionFinder:
    """Build the real finder with a stub clock that runs a fixed offset ahead of real time.

    Args:
        history_store (FilesystemSessionHistoryStore): Real history store.
        lease_store (SessionOwnershipLeaseStore): Real lease store.
        gateway (ChannelGateway): Open gateway holding the agent participants.
        clock_offset_seconds (float): Seconds added to the real clock.

    Returns:
        LiveSessionFinder: Finder whose ``now`` is ``utc_now() + clock_offset_seconds``.
    """
    reader: SessionHistoryReader = SessionHistoryReader(history_store=history_store)
    return LiveSessionFinder(
        lease_store=lease_store,
        gateway=gateway,
        history_store=history_store,
        history_reader=reader,
        clock=lambda: utc_now() + timedelta(seconds=clock_offset_seconds),
    )


def rewrite_lease(
    *,
    history_store: FilesystemSessionHistoryStore,
    session_id: str,
    **overrides: object,
) -> None:
    """Replace a session's ``owner.json`` with the same lease carrying some fields changed.

    Args:
        history_store (FilesystemSessionHistoryStore): Store whose root holds the lease.
        session_id (str): Session whose lease is rewritten.
        **overrides (object): Lease fields to change, such as ``pid`` or ``host``.
    """
    lease_path: Path = history_store.root / session_id / "owner.json"
    lease: SessionOwnershipLeaseDAO = SessionOwnershipLeaseDAO.model_validate_json(
        lease_path.read_text(encoding="utf-8")
    )
    lease_path.write_text(lease.model_copy(update=overrides).model_dump_json(), encoding="utf-8")


SLOW_LEASE_SCAN_SECONDS: float = 0.5
MIN_TICKS_DURING_SCAN: int = 10


class SlowLeaseScanStore(SessionOwnershipLeaseStore):
    """Lease store whose directory scan takes SLOW_LEASE_SCAN_SECONDS, as a large lease directory can."""

    def list_live_leases(self, *, now: datetime) -> list[SessionOwnershipLeaseDAO]:
        """Block for the scan time, then return the real scan result.

        Args:
            now (datetime): Reference instant passed to the real scan.

        Returns:
            list[SessionOwnershipLeaseDAO]: The real scan result.
        """
        time.sleep(SLOW_LEASE_SCAN_SECONDS)
        return super().list_live_leases(now=now)


class TestLiveSessionFinder:
    """A session is listed only when its lease, participant and metadata all agree."""

    async def test_lists_session_when_every_signal_agrees(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """Control case: with all three signals fresh, the session is listed as live."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        listed: list[LocalSessionSummaryDAO] = await finder.list_live_sessions()

        assert [summary.session_id for summary in listed] == [session_id]
        assert listed[0].availability == "live"
        assert listed[0].owner_kind == "tui"

    @pytest.mark.parametrize(
        ("failing_signal", "clock_offset_seconds"),
        [
            ("lease_expired", 6.0),
            ("owner_process_dead", 0.0),
            ("other_host", 0.0),
            ("participant_closed", 0.0),
            ("heartbeat_16s_old", 16.0),
        ],
        ids=["lease-expired", "owner-process-dead", "other-host", "participant-closed", "heartbeat-16s-old"],
    )
    async def test_excludes_session_when_any_signal_fails(
        self,
        failing_signal: str,
        clock_offset_seconds: float,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """Each failing signal alone removes the session from the live list."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        await open_live_signals(
            lease_store=lease_store,
            gateway=channel_gateway,
            session_id=session_id,
            ttl_seconds=5.0 if failing_signal == "lease_expired" else 30.0,
        )
        if failing_signal == "owner_process_dead":
            rewrite_lease(history_store=session_history_store, session_id=session_id, pid=dead_process_id())
        if failing_signal == "other_host":
            rewrite_lease(
                history_store=session_history_store, session_id=session_id, host="other-host.invalid"
            )
        if failing_signal == "participant_closed":
            await channel_gateway.close_agent(
                session_id=channel_participant_id_for_session(session_id=session_id),
                reason="session_closed",
            )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store,
            lease_store=lease_store,
            gateway=channel_gateway,
            clock_offset_seconds=clock_offset_seconds,
        )

        listed: list[LocalSessionSummaryDAO] = await finder.list_live_sessions()

        assert session_id not in [summary.session_id for summary in listed]
        assert await finder.find_live_session(session_id=session_id) is None

    async def test_excludes_session_whose_metadata_is_missing(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
    ) -> None:
        """A live lease without a session.json is skipped, not listed with guessed fields."""
        session_id: str = str(uuid4())
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        listed: list[LocalSessionSummaryDAO] = await finder.list_live_sessions()

        assert listed == []

    async def test_excludes_session_whose_metadata_is_corrupt(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """An invalid session.json removes the session instead of failing the whole list."""
        healthy_id: str = str(uuid4())
        corrupt_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=healthy_id, workdir=tmp_path
        )
        await register_session_metadata(
            history_store=session_history_store, session_id=corrupt_id, workdir=tmp_path
        )
        (session_history_store.root / corrupt_id / "session.json").write_text("{broken", encoding="utf-8")
        for session_id in (healthy_id, corrupt_id):
            await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        listed: list[LocalSessionSummaryDAO] = await finder.list_live_sessions()

        assert [summary.session_id for summary in listed] == [healthy_id]

    async def test_label_falls_back_to_short_session_id_when_unnamed(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """Without a session name the label is ``Session `` plus the first eight id characters."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summary: LocalSessionSummaryDAO | None = await finder.find_live_session(session_id=session_id)

        assert summary is not None
        assert summary.label == "Untitled discussion"
        assert summary.label_source == "untitled"
        assert summary.project_path == str(tmp_path.resolve())
        assert summary.project_name == tmp_path.name

    async def test_label_uses_the_generated_topic_and_carries_the_short_id(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """113.a.2.7: an unnamed session shows its topic; ``short_id`` is the first eight id characters."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        await session_history_store.update_session_metadata(
            session_id=session_id, topic_name="Desktop table rendering fix"
        )
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summary: LocalSessionSummaryDAO | None = await finder.find_live_session(session_id=session_id)

        assert summary is not None
        assert summary.label == "Desktop table rendering fix"
        assert summary.topic_name == "Desktop table rendering fix"
        assert summary.short_id == session_id[:8]

    async def test_session_name_wins_over_the_topic_which_stays_stored(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A6: after ``/rename`` the label is the name; the topic is kept."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store,
            session_id=session_id,
            workdir=tmp_path,
            session_name="Refactor parser",
        )
        await session_history_store.update_session_metadata(session_id=session_id, topic_name="Some topic")
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summary: LocalSessionSummaryDAO | None = await finder.find_live_session(session_id=session_id)

        assert summary is not None
        assert summary.label == "Refactor parser"
        assert summary.topic_name == "Some topic"

    async def test_lists_most_recently_updated_sessions_first(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A session that received history most recently is listed first."""
        older_id: str = str(uuid4())
        newer_id: str = str(uuid4())
        for session_id in (older_id, newer_id):
            await register_session_metadata(
                history_store=session_history_store, session_id=session_id, workdir=tmp_path
            )
            await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        await append_history_event(
            history_store=session_history_store,
            session_id=newer_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="latest"),
        )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        listed: list[LocalSessionSummaryDAO] = await finder.list_live_sessions()

        assert [summary.session_id for summary in listed] == [newer_id, older_id]

    async def test_lists_at_most_the_maximum_number_of_sessions(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """The live list is capped at MAX_LISTED_SESSIONS even when more sessions are live."""
        session_ids: list[str] = [str(uuid4()) for _ in range(MAX_LISTED_SESSIONS + 1)]
        for session_id in session_ids:
            await register_session_metadata(
                history_store=session_history_store, session_id=session_id, workdir=tmp_path
            )
            await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        listed: list[LocalSessionSummaryDAO] = await finder.list_live_sessions()

        assert len(listed) == MAX_LISTED_SESSIONS

    async def test_lease_scan_does_not_block_the_event_loop(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A slow lease scan runs off the loop, so other tasks keep ticking while the listing waits for it."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        finder: LiveSessionFinder = LiveSessionFinder(
            lease_store=SlowLeaseScanStore(history_root=session_history_store.root),
            gateway=channel_gateway,
            history_store=session_history_store,
            history_reader=SessionHistoryReader(history_store=session_history_store),
        )
        ticks: list[int] = []

        async def tick_until_cancelled() -> None:
            while True:
                ticks.append(len(ticks))
                await asyncio.sleep(0.01)

        ticker: asyncio.Task[None] = asyncio.create_task(tick_until_cancelled())
        try:
            await finder.list_sessions()
        finally:
            ticker.cancel()

        assert len(ticks) >= MIN_TICKS_DURING_SCAN


async def test_label_uses_first_message_line_within_read_budget(
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
    tmp_path: Path,
) -> None:
    """First messages supply labels and unchanged misses are not read again."""
    class CountingStore(FilesystemSessionHistoryStore):
        reads: int = 0
        read_ids: list[str]

        def __init__(self, *, root: Path) -> None:
            super().__init__(root=root)
            self.read_ids = []

        async def find_first_user_message_text(self, *, session_id: str, max_bytes: int) -> str | None:
            self.reads += 1
            self.read_ids.append(session_id)
            return await super().find_first_user_message_text(session_id=session_id, max_bytes=max_bytes)

    store = CountingStore(root=session_history_store.root)
    message_id = str(uuid4())
    await register_session_metadata(history_store=store, session_id=message_id, workdir=tmp_path)
    await append_history_event(history_store=store, session_id=message_id, kind="user_message",
                               payload=SessionHistoryEventPayloadDAO(role="user", content="  Hello   world \nsecond line"))
    for _ in range(199):
        await register_session_metadata(history_store=store, session_id=str(uuid4()), workdir=tmp_path)
    finder = build_finder(history_store=store, lease_store=lease_store, gateway=channel_gateway)
    first = await finder.list_sessions()
    assert store.reads == 16
    # Each poll spends its budget on previously unread sessions, never repeated misses.
    for _ in range(12):
        await finder.list_sessions()
    assert len(store.read_ids) == len(set(store.read_ids))
    before = store.reads
    second = await finder.list_sessions()
    assert store.reads == before
    summary = next(item for item in second if item.session_id == message_id)
    assert summary.label == "Hello world"
    assert summary.label_source == "first_message"
    assert all(item.label_source == "untitled" for item in first if item.session_id != message_id)


async def test_first_message_read_is_bounded_and_skips_torn_records(
    session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
) -> None:
    """Read only complete records inside the supplied byte budget from the real active log."""
    session_id = str(uuid4())
    await register_session_metadata(history_store=session_history_store, session_id=session_id, workdir=tmp_path)
    await append_history_event(
        history_store=session_history_store, session_id=session_id, kind="user_message",
        payload=SessionHistoryEventPayloadDAO(role="user", content="first message"),
    )
    path = session_history_store.root / session_id / "events.jsonl"
    record = path.read_bytes()
    assert await session_history_store.find_first_user_message_text(session_id=session_id, max_bytes=len(record) - 1) is None
    assert await session_history_store.find_first_user_message_text(session_id=session_id, max_bytes=len(record)) == "first message"
    path.write_bytes(b'{"broken"\n' + record + record[:-1])
    assert await session_history_store.find_first_user_message_text(session_id=session_id, max_bytes=65536) == "first message"
    path.write_bytes(record[:-1])
    assert await session_history_store.find_first_user_message_text(session_id=session_id, max_bytes=65536) is None


async def test_first_message_read_rejects_symlink_and_missing_log(
    session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
) -> None:
    """Missing and symlinked logs do not disclose another file's contents."""
    session_id = str(uuid4())
    await register_session_metadata(history_store=session_history_store, session_id=session_id, workdir=tmp_path)
    path = session_history_store.root / session_id / "events.jsonl"
    path.unlink(missing_ok=True)
    assert await session_history_store.find_first_user_message_text(session_id=session_id, max_bytes=65536) is None
    target = tmp_path / "target.jsonl"
    target.write_text('secret\n', encoding="utf-8")
    path.symlink_to(target)
    assert await session_history_store.find_first_user_message_text(session_id=session_id, max_bytes=65536) is None


async def test_first_message_read_does_not_wait_for_writer_lock(
    session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
) -> None:
    """A bounded observation completes while the same store's writer lock is held."""
    session_id = str(uuid4())
    await register_session_metadata(history_store=session_history_store, session_id=session_id, workdir=tmp_path)
    await append_history_event(
        history_store=session_history_store, session_id=session_id, kind="user_message",
        payload=SessionHistoryEventPayloadDAO(role="user", content="available"),
    )
    async with session_history_store._lock:
        result = await asyncio.wait_for(
            session_history_store.find_first_user_message_text(session_id=session_id, max_bytes=65536),
            timeout=2.0,
        )
    assert result == "available"


async def test_labels_choose_name_then_topic_then_truncated_message(
    session_history_store: FilesystemSessionHistoryStore, lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway, tmp_path: Path,
) -> None:
    """Names and topics take precedence; only the first message line is normalized and truncated."""
    ids = [str(uuid4()) for _ in range(4)]
    for session_id in ids:
        await register_session_metadata(history_store=session_history_store, session_id=session_id, workdir=tmp_path)
    for session_id in ids[:3]:
        await append_history_event(
            history_store=session_history_store, session_id=session_id, kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="  " + "x" * 81 + "\nignored"),
        )
    await session_history_store.update_session_metadata(session_id=ids[0], topic_name="Topic")
    await session_history_store.rename_session(session_id=ids[0], session_name="Name")
    await session_history_store.update_session_metadata(session_id=ids[1], topic_name="Topic")
    finder = build_finder(history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway)
    summaries = {item.session_id: item for item in await finder.list_sessions()}
    assert [(summaries[i].label, summaries[i].label_source) for i in ids] == [
        ("Name", "name"), ("Topic", "topic"), ("x" * 79 + "…", "first_message"),
        ("Untitled discussion", "untitled"),
    ]


async def test_memoized_miss_is_retried_when_sequence_advances(
    session_history_store: FilesystemSessionHistoryStore, lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway, tmp_path: Path,
) -> None:
    """A later message replaces the cached untitled result when its history sequence advances."""
    session_id = str(uuid4())
    await register_session_metadata(history_store=session_history_store, session_id=session_id, workdir=tmp_path)
    finder = build_finder(history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway)
    assert (await finder.list_sessions())[0].label_source == "untitled"
    await append_history_event(
        history_store=session_history_store, session_id=session_id, kind="user_message",
        payload=SessionHistoryEventPayloadDAO(role="user", content="New title"),
    )
    summary = (await finder.list_sessions())[0]
    assert (summary.label, summary.label_source) == ("New title", "first_message")
