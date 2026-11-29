"""Domain tests for the three session states (113.a.2.3 §2.1 and §6.2; acceptance A1 and A2).

Real lease files, a real ``channels.db``, real ``session.json`` and real ``events.jsonl``
under the per-test SLO_HOME. The clock is real and no collaborator is patched.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.dao import SessionHistoryEventPayloadDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.dao import utc_now
from src.channels.gateway import ChannelGateway
from src.desktop.sessions.dao import LocalSessionSummaryDAO
from src.desktop.sessions.finder import MAX_LISTED_SESSIONS, LiveSessionFinder
from tests.desktop.conftest import (
    append_history_event,
    build_session_finder,
    open_agent_participant,
    open_live_signals,
    register_session_metadata,
)


async def test_states_from_signals(
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
    tmp_path: Path,
) -> None:
    """A lease with a fresh participant is live, a participant alone is headless, neither is stopped.

    Activity follows the signals: a stopped session is always idle, even when its last run never finished.
    """
    live_session_id: str = str(uuid4())
    headless_session_id: str = str(uuid4())
    stopped_session_id: str = str(uuid4())
    for session_id in (live_session_id, headless_session_id, stopped_session_id):
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="run_started",
            payload=SessionHistoryEventPayloadDAO(content="Refactor the parser"),
        )
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=live_session_id)
    await open_agent_participant(gateway=channel_gateway, session_id=headless_session_id)
    finder: LiveSessionFinder = build_session_finder(
        history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
    )

    sessions: list[LocalSessionSummaryDAO] = await finder.list_sessions()

    by_session_id: dict[str, LocalSessionSummaryDAO] = {summary.session_id: summary for summary in sessions}
    assert set(by_session_id) == {live_session_id, headless_session_id, stopped_session_id}
    live: LocalSessionSummaryDAO = by_session_id[live_session_id]
    assert (live.availability, live.owner_kind, live.activity) == ("live", "tui", "working")
    headless: LocalSessionSummaryDAO = by_session_id[headless_session_id]
    assert (headless.availability, headless.owner_kind, headless.activity) == ("headless", None, "working")
    stopped: LocalSessionSummaryDAO = by_session_id[stopped_session_id]
    assert (stopped.availability, stopped.owner_kind, stopped.activity) == ("stopped", None, "idle")


async def test_listing_is_bounded(
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
    tmp_path: Path,
) -> None:
    """With more sessions on disk than the limit, only the newest MAX_LISTED_SESSIONS are listed."""
    session_count: int = MAX_LISTED_SESSIONS + 50
    first_updated_at: datetime = utc_now() - timedelta(days=1)
    session_ids: list[str] = []
    for index in range(session_count):
        session_id: str = str(uuid4())
        session_ids.append(session_id)
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        metadata = await session_history_store.read_metadata(session_id=session_id)
        await session_history_store.write_metadata(
            metadata=metadata.model_copy(update={"updated_at": first_updated_at + timedelta(minutes=index)})
        )
    finder: LiveSessionFinder = build_session_finder(
        history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
    )

    sessions: list[LocalSessionSummaryDAO] = await finder.list_sessions()

    newest_session_ids: list[str] = list(reversed(session_ids[-MAX_LISTED_SESSIONS:]))
    assert [summary.session_id for summary in sessions] == newest_session_ids


async def test_metadata_listing_rejects_a_limit_below_one(
    session_history_store: FilesystemSessionHistoryStore,
) -> None:
    """A listing limit below one is a caller error, rejected instead of returning an empty or sliced list."""
    with pytest.raises(ValueError, match="positive integer"):
        await session_history_store.list_session_metadata(limit=0)
