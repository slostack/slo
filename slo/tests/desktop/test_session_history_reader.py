"""Domain tests for ``SessionHistoryReader``'s window rules (113.a.2.1 §5.3-§5.5, §9).

Real ``events.jsonl`` under the per-test SLO_HOME. Three messages of about 400 KB each
exceed the 1 MiB read budget, so the newest window is truncated without writing
thousands of events. The only stub is a history store whose log turns unreadable, passed
in through the constructor.
"""

from __future__ import annotations

import errno
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from uuid import uuid4

from src.agents.slo_agent.history.dao import (
    HISTORY_OBSERVATION_MAX_BYTES,
    HISTORY_OBSERVATION_MAX_EVENTS,
    HistoryObservationWindowDAO,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.history.dao import HistoryFollowUpdateDAO, HistoryPageDAO
from src.desktop.history.reader import SessionHistoryReader
from tests.desktop.conftest import append_history_event, register_session_metadata

LARGE_MESSAGE_CHARS: int = 400_000
"""Three messages of this size overflow the 1 MiB window, so the window keeps only the newest two."""
MESSAGE_COUNT: int = 3
FOLLOW_POLL_SECONDS: float = 0.01


class HistoryTurnsUnreadableStore(FilesystemSessionHistoryStore):
    """Stub history store: the first observation succeeds, then the log cannot be read."""

    def __init__(self, *, root: Path) -> None:
        """Bind the stub to the same history root as the real store.

        Args:
            root (Path): History root that holds the seeded session.
        """
        super().__init__(root=root)
        self._observations: int = 0

    async def load_observation_window(
        self,
        *,
        session_id: str,
        max_bytes: int = HISTORY_OBSERVATION_MAX_BYTES,
        max_events: int = HISTORY_OBSERVATION_MAX_EVENTS,
    ) -> HistoryObservationWindowDAO:
        """Serve the first window for real, then fail as a permission change would.

        Args:
            session_id (str): Session whose log is observed.
            max_bytes (int): Byte budget passed to the real store.
            max_events (int): Event budget passed to the real store.

        Returns:
            HistoryObservationWindowDAO: The real window for the first observation.

        Raises:
            OSError: On every observation after the first.
        """
        self._observations += 1
        if self._observations > 1:
            raise OSError(errno.EACCES, "history file is not readable")
        return await super().load_observation_window(
            session_id=session_id,
            max_bytes=max_bytes,
            max_events=max_events,
        )


async def seed_large_messages(
    *,
    history_store: FilesystemSessionHistoryStore,
    session_id: str,
    tmp_path: Path,
) -> list[SessionHistoryEventDAO]:
    """Create a session whose log is larger than one read window.

    Args:
        history_store (FilesystemSessionHistoryStore): Real store that owns the session.
        session_id (str): Canonical session id.
        tmp_path (Path): Working directory recorded in session.json.

    Returns:
        list[SessionHistoryEventDAO]: The seeded events, in sequence order.
    """
    await register_session_metadata(history_store=history_store, session_id=session_id, workdir=tmp_path)
    seeded: list[SessionHistoryEventDAO] = []
    for index in range(MESSAGE_COUNT):
        seeded.append(
            await append_history_event(
                history_store=history_store,
                session_id=session_id,
                kind="user_message",
                payload=SessionHistoryEventPayloadDAO(
                    role="user",
                    content=f"message {index + 1} " + "x" * LARGE_MESSAGE_CHARS,
                ),
            )
        )
    return seeded


class TestReadPage:
    """A page says when events before its first one are missing from the window."""

    async def test_page_from_the_start_reports_earlier_events_omitted(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A truncated window read from sequence 0 cannot show sequence 1, so the page says so."""
        session_id: str = str(uuid4())
        await seed_large_messages(
            history_store=session_history_store, session_id=session_id, tmp_path=tmp_path
        )
        reader: SessionHistoryReader = SessionHistoryReader(history_store=session_history_store)

        page: HistoryPageDAO = await reader.read_page(session_id=session_id, after_sequence=0)

        assert [event.sequence for event in page.events] == [2, 3]
        assert page.earlier_omitted is True
        assert page.last_sequence == MESSAGE_COUNT

    async def test_page_is_not_marked_omitted_when_the_caller_already_holds_the_event_before_the_window(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """With sequence 1 already held, the first event in the window follows it directly, so nothing is missing."""
        session_id: str = str(uuid4())
        await seed_large_messages(
            history_store=session_history_store, session_id=session_id, tmp_path=tmp_path
        )
        reader: SessionHistoryReader = SessionHistoryReader(history_store=session_history_store)

        page: HistoryPageDAO = await reader.read_page(session_id=session_id, after_sequence=1)

        assert [event.sequence for event in page.events] == [2, 3]
        assert page.earlier_omitted is False


class TestDescribeActivity:
    """Activity is unknown whenever the window cannot prove the last run's state."""

    async def test_activity_is_unknown_when_a_truncated_window_holds_no_run_event(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A run may have started before the window, so no run event in a truncated window means unknown."""
        session_id: str = str(uuid4())
        await seed_large_messages(
            history_store=session_history_store, session_id=session_id, tmp_path=tmp_path
        )
        reader: SessionHistoryReader = SessionHistoryReader(history_store=session_history_store)

        activity: str = await reader.describe_activity(session_id=session_id)

        assert activity == "unknown"

    async def test_activity_is_idle_when_a_complete_window_holds_no_run_event(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """A short history that fits the window has no run before it, so no run event means idle."""
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="hello"),
        )
        reader: SessionHistoryReader = SessionHistoryReader(history_store=session_history_store)

        activity: str = await reader.describe_activity(session_id=session_id)

        assert activity == "idle"


class TestFollow:
    """A follow resets when the renderer's cursor cannot be continued from the window."""

    async def test_follow_resets_when_a_truncated_window_starts_beyond_the_cursor(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """Events the renderer never saw are hidden before the window, so the first tick is a reset, not an append."""
        session_id: str = str(uuid4())
        await seed_large_messages(
            history_store=session_history_store, session_id=session_id, tmp_path=tmp_path
        )
        reader: SessionHistoryReader = SessionHistoryReader(
            history_store=session_history_store, poll_seconds=FOLLOW_POLL_SECONDS
        )

        async with aclosing(reader.follow(session_id=session_id, after_sequence=0)) as updates:
            first: HistoryFollowUpdateDAO = await anext(updates)

        assert first.kind == "history_reset"
        assert first.page is not None
        assert [event.sequence for event in first.page.events] == [2, 3]
        assert first.page.last_sequence == MESSAGE_COUNT

    async def test_follow_ends_with_one_follow_failed_when_history_becomes_unreadable(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        tmp_path: Path,
    ) -> None:
        """Once the log cannot be read, the follow yields one follow_failed with a safe code and stops.

        Since 114.a.3 a tick reads only a changed file, so the test appends after the first
        update; the next read is the one that fails.
        """
        session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="before the failure"),
        )
        unreadable_store: HistoryTurnsUnreadableStore = HistoryTurnsUnreadableStore(
            root=session_history_store.root
        )
        reader: SessionHistoryReader = SessionHistoryReader(
            history_store=unreadable_store, poll_seconds=FOLLOW_POLL_SECONDS
        )

        follow: AsyncGenerator[HistoryFollowUpdateDAO, None] = reader.follow(
            session_id=session_id, after_sequence=0
        )
        first: HistoryFollowUpdateDAO = await anext(follow)
        await append_history_event(
            history_store=session_history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="after the failure"),
        )
        updates: list[HistoryFollowUpdateDAO] = [first, *await _collect_updates(updates=follow)]

        assert [update.kind for update in updates] == ["history_events", "follow_failed"]
        failure: HistoryFollowUpdateDAO = updates[-1]
        assert failure.error is not None
        assert failure.error.code == "history_unavailable"
        assert failure.page is None


async def _collect_updates(
    *, updates: AsyncGenerator[HistoryFollowUpdateDAO, None]
) -> list[HistoryFollowUpdateDAO]:
    """Drain a follow until it ends.

    Args:
        updates (AsyncIterator[HistoryFollowUpdateDAO]): The follow to drain.

    Returns:
        list[HistoryFollowUpdateDAO]: Every update the follow yielded, in order.
    """
    collected: list[HistoryFollowUpdateDAO] = []
    async with aclosing(updates) as closing_updates:
        async for update in closing_updates:
            collected.append(update)
    return collected


class TestSlashCommandView:
    """A slash_command record reaches the renderer with its command fields (113.a.2.6 §6.2)."""

    async def test_page_carries_command_line_result_status_and_draft(self, tmp_path: Path) -> None:
        """The view maps content, message and metadata to the allowlisted fields."""
        history_store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path)
        session_id: str = str(uuid4())
        await register_session_metadata(history_store=history_store, session_id=session_id, workdir=tmp_path)
        await append_history_event(
            history_store=history_store,
            session_id=session_id,
            kind="slash_command",
            payload=SessionHistoryEventPayloadDAO(
                content="/model gpt-5",
                message="Cannot switch now.",
                metadata={
                    "channel_message_id": "row-1",
                    "command_status": "refused",
                    "restore_draft": "/model gpt-5",
                },
            ),
        )

        page: HistoryPageDAO = await SessionHistoryReader(history_store=history_store).read_page(
            session_id=session_id, after_sequence=0
        )

        (view,) = page.events
        assert view.kind == "slash_command"
        assert view.text == "/model gpt-5"
        assert view.result_text == "Cannot switch now."
        assert view.command_status == "refused"
        assert view.restore_draft == "/model gpt-5"
        assert view.channel_message_id == "row-1"

    async def test_other_kinds_carry_no_command_fields(self, tmp_path: Path) -> None:
        """A user message leaves the command fields empty."""
        history_store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path)
        session_id: str = str(uuid4())
        await register_session_metadata(history_store=history_store, session_id=session_id, workdir=tmp_path)
        await append_history_event(
            history_store=history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="hi"),
        )

        page: HistoryPageDAO = await SessionHistoryReader(history_store=history_store).read_page(
            session_id=session_id, after_sequence=0
        )

        (view,) = page.events
        assert (view.result_text, view.command_status, view.restore_draft) == (None, None, None)


class TestCommandProgressAndSettingsLineView:
    """The 113.a.2.7 events reach the renderer with their allowlisted fields."""

    async def test_command_start_carries_line_and_message_id(self, tmp_path: Path) -> None:
        """A slash_command_started view has the command line as text and its channel message id."""
        history_store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path)
        session_id: str = str(uuid4())
        await register_session_metadata(history_store=history_store, session_id=session_id, workdir=tmp_path)
        await append_history_event(
            history_store=history_store,
            session_id=session_id,
            kind="slash_command_started",
            payload=SessionHistoryEventPayloadDAO(
                content="/compact", metadata={"channel_message_id": "row-1"}
            ),
        )

        page: HistoryPageDAO = await SessionHistoryReader(history_store=history_store).read_page(
            session_id=session_id, after_sequence=0
        )

        (view,) = page.events
        assert (view.kind, view.text, view.channel_message_id) == (
            "slash_command_started",
            "/compact",
            "row-1",
        )
        assert (view.result_text, view.command_status) == (None, None)
        assert (view.model_name, view.reasoning_level) == (None, None)

    async def test_settings_line_carries_previous_and_current_values(self, tmp_path: Path) -> None:
        """A session_settings_changed view has the four settings fields."""
        history_store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path)
        session_id: str = str(uuid4())
        await register_session_metadata(history_store=history_store, session_id=session_id, workdir=tmp_path)
        await append_history_event(
            history_store=history_store,
            session_id=session_id,
            kind="session_settings_changed",
            payload=SessionHistoryEventPayloadDAO(
                metadata={
                    "previous_model_name": "gpt-5.6-terra",
                    "previous_reasoning_level": "medium",
                    "model_name": "gpt-6-luna",
                    "reasoning_level": "xhigh",
                    "request_id": "req-1",
                }
            ),
        )

        page: HistoryPageDAO = await SessionHistoryReader(history_store=history_store).read_page(
            session_id=session_id, after_sequence=0
        )

        (view,) = page.events
        assert view.kind == "session_settings_changed"
        assert (view.previous_model_name, view.previous_reasoning_level) == ("gpt-5.6-terra", "medium")
        assert (view.model_name, view.reasoning_level) == ("gpt-6-luna", "xhigh")

    async def test_other_kinds_carry_no_settings_fields(self, tmp_path: Path) -> None:
        """A user message leaves the settings fields empty."""
        history_store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path)
        session_id: str = str(uuid4())
        await register_session_metadata(history_store=history_store, session_id=session_id, workdir=tmp_path)
        await append_history_event(
            history_store=history_store,
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(role="user", content="hi", model_name="x"),
        )

        page: HistoryPageDAO = await SessionHistoryReader(history_store=history_store).read_page(
            session_id=session_id, after_sequence=0
        )

        (view,) = page.events
        assert (view.previous_model_name, view.previous_reasoning_level) == (None, None)
        assert (view.model_name, view.reasoning_level) == (None, None)
