"""Follow tick skip (114 §5.3, decision D15): an unchanged events file costs one stat per tick.

Real ``FilesystemSessionHistoryStore`` and real files under the per-test SLO_HOME. The reader's
``window_reads`` counter is the observable cost: it rises only when a tick reads the window.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from uuid import uuid4

from src.agents.slo_agent.history.dao import SessionHistoryEventPayloadDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.history.dao import HistoryFollowUpdateDAO
from src.desktop.history.reader import SessionHistoryReader
from tests.desktop.conftest import append_history_event, register_session_metadata

FOLLOW_POLL_SECONDS: float = 0.01
IDLE_TICKS_SECONDS: float = 0.15
"""About fifteen poll ticks: long enough for an unskipped follow to read the window many times."""
NEXT_UPDATE_TIMEOUT_SECONDS: float = 5.0


async def _append_user_message(
    *, history_store: FilesystemSessionHistoryStore, session_id: str, text: str
) -> None:
    """Append one user message through the real store.

    Args:
        history_store (FilesystemSessionHistoryStore): Store that owns the session.
        session_id (str): Session the event belongs to.
        text (str): Message content.
    """
    await append_history_event(
        history_store=history_store,
        session_id=session_id,
        kind="user_message",
        payload=SessionHistoryEventPayloadDAO(role="user", content=text),
    )


async def _seeded_session(*, history_store: FilesystemSessionHistoryStore, workdir: Path) -> str:
    """Create a session with one user message.

    Args:
        history_store (FilesystemSessionHistoryStore): Store that owns the session.
        workdir (Path): Working directory recorded in session.json.

    Returns:
        str: The new session id.
    """
    session_id: str = str(uuid4())
    await register_session_metadata(history_store=history_store, session_id=session_id, workdir=workdir)
    await _append_user_message(history_store=history_store, session_id=session_id, text="first")
    return session_id


async def _next_update(*, updates: AsyncGenerator[HistoryFollowUpdateDAO, None]) -> HistoryFollowUpdateDAO:
    """Wait for the follow's next update, bounded so a broken skip fails instead of hanging.

    Args:
        updates (AsyncGenerator[HistoryFollowUpdateDAO, None]): The running follow.

    Returns:
        HistoryFollowUpdateDAO: The next yielded update.
    """
    return await asyncio.wait_for(anext(updates), timeout=NEXT_UPDATE_TIMEOUT_SECONDS)


class TestFollowTickSkip:
    """A follow reads the window only when the events file changed since its last read."""

    async def test_unchanged_file_is_not_read_again_and_an_append_arrives_on_the_next_tick(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """After the first read, idle ticks do not read; an appended event is read and delivered."""
        session_id: str = await _seeded_session(history_store=session_history_store, workdir=tmp_path)
        reader: SessionHistoryReader = SessionHistoryReader(
            history_store=session_history_store, poll_seconds=FOLLOW_POLL_SECONDS
        )

        async with aclosing(reader.follow(session_id=session_id, after_sequence=0)) as updates:
            first: HistoryFollowUpdateDAO = await _next_update(updates=updates)
            waiting: asyncio.Task[HistoryFollowUpdateDAO] = asyncio.create_task(_next_update(updates=updates))
            await asyncio.sleep(IDLE_TICKS_SECONDS)
            reads_while_idle: int = reader.window_reads
            await _append_user_message(
                history_store=session_history_store, session_id=session_id, text="second"
            )
            appended: HistoryFollowUpdateDAO = await waiting

        assert first.kind == "history_events"
        assert reads_while_idle == 1
        assert appended.kind == "history_events"
        assert appended.page is not None
        assert [event.text for event in appended.page.events] == ["second"]
        assert reader.window_reads == 2

    async def test_replaced_file_with_the_same_size_is_read_and_announced_as_a_reset(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A rename over the log (new inode, same bytes) changes the stamp, so the tick reads and resets."""
        session_id: str = await _seeded_session(history_store=session_history_store, workdir=tmp_path)
        events_path: Path = session_history_store.root / session_id / "events.jsonl"
        reader: SessionHistoryReader = SessionHistoryReader(
            history_store=session_history_store, poll_seconds=FOLLOW_POLL_SECONDS
        )

        async with aclosing(reader.follow(session_id=session_id, after_sequence=0)) as updates:
            await _next_update(updates=updates)
            waiting: asyncio.Task[HistoryFollowUpdateDAO] = asyncio.create_task(_next_update(updates=updates))
            await asyncio.sleep(IDLE_TICKS_SECONDS)
            replacement: Path = events_path.with_name("events.jsonl.replacement")
            shutil.copy2(events_path, replacement)
            os.replace(replacement, events_path)
            reset: HistoryFollowUpdateDAO = await waiting

        assert reset.kind == "history_reset"
        assert reset.page is not None
        assert [event.text for event in reset.page.events] == ["first"]

    async def test_missing_events_file_is_not_read_and_does_not_end_the_follow(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """With no events file the follow keeps ticking without a read; the first event is delivered."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        (session_history_store.root / session_id / "events.jsonl").unlink()
        reader: SessionHistoryReader = SessionHistoryReader(
            history_store=session_history_store, poll_seconds=FOLLOW_POLL_SECONDS
        )

        async with aclosing(reader.follow(session_id=session_id, after_sequence=0)) as updates:
            waiting: asyncio.Task[HistoryFollowUpdateDAO] = asyncio.create_task(_next_update(updates=updates))
            await asyncio.sleep(IDLE_TICKS_SECONDS)
            reads_while_missing: int = reader.window_reads
            ended_while_missing: bool = waiting.done()
            await _append_user_message(
                history_store=session_history_store, session_id=session_id, text="hello"
            )
            delivered: HistoryFollowUpdateDAO = await waiting

        assert reads_while_missing == 0
        assert ended_while_missing is False
        assert delivered.kind == "history_events"
        assert delivered.page is not None
        assert [event.text for event in delivered.page.events] == ["hello"]
