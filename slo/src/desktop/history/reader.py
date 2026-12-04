"""SessionHistoryReader: the one owner of page, cursor, gap, reset and activity rules (113.a.2.1 §5.3-§5.5).

The reader reads through ``FilesystemSessionHistoryStore.load_observation_window``, which
never repairs, locks or writes history. Reading does not need a live lease: a stopped
session's history can still be shown.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Optional

from config.logger import log_error
from src.agents.slo_agent.history.dao import (
    HistoryObservationWindowDAO,
    SessionHistoryEventDAO,
    SessionHistoryMetadataDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.history.dao import (
    HistoryEventViewDAO,
    HistoryFollowUpdateDAO,
    HistoryPageDAO,
    SessionActivity,
    ToolFileChangeBudget,
)
from src.desktop.protocol import DesktopErrorDAO, DesktopRequestError
from src.desktop.sessions.dao import is_canonical_session_id

__all__ = [
    "HISTORY_WINDOW_MAX_BYTES",
    "HISTORY_WINDOW_MAX_EVENTS",
    "SessionHistoryReader",
    "read_readable_metadata",
]

HISTORY_WINDOW_MAX_BYTES: int = 1_048_576
HISTORY_WINDOW_MAX_EVENTS: int = 1_000
"""Budget of one read or follow tick: the newest 1 MiB, at most 1,000 events."""

_RUN_LIFECYCLE_KINDS: frozenset[str] = frozenset(
    {"run_started", "run_completed", "run_failed", "run_aborted"}
)


class SessionHistoryReader:
    """Reads bounded pages of one session's history and follows its new events.

    WHAT: Turns the newest bounded window of ``events.jsonl`` into pages, follow updates
        and an activity verdict, and owns the rules that decide when a renderer must
        append or reset.
    WHO: The helper router serves read_session_history and follow_session_history from
        here; LiveSessionFinder asks it for activity.
    WHEN: Each read is a single call. Each follow is one asyncio task per subscription
        that polls every ``poll_seconds`` until it ends.
    """

    def __init__(self, *, history_store: FilesystemSessionHistoryStore, poll_seconds: float = 0.25) -> None:
        """Bind the reader to a history store and a follow poll interval.

        Args:
            history_store (FilesystemSessionHistoryStore): Store whose windows are read.
            poll_seconds (float, optional): Delay between follow ticks, in seconds. Defaults to 0.25.
        """
        self._history_store: FilesystemSessionHistoryStore = history_store
        self._poll_seconds: float = poll_seconds
        self.window_reads: int = 0
        """Windows read by follow ticks. A skipped tick (unchanged file) does not count (114 §5.3)."""

    async def ensure_readable(self, *, session_id: str) -> None:
        """Refuse a session id that is not a canonical UUID or has no readable metadata.

        Args:
            session_id (str): Requested session id.

        Raises:
            DesktopRequestError: ``invalid_request`` for a non-canonical id,
                ``session_not_found`` when session.json is missing, and
                ``history_unavailable`` when it cannot be read or parsed.
        """
        await read_readable_metadata(history_store=self._history_store, session_id=session_id)

    async def read_page(self, *, session_id: str, after_sequence: int) -> HistoryPageDAO:
        """Return the events newer than ``after_sequence`` from the newest bounded window.

        Args:
            session_id (str): Canonical session id.
            after_sequence (int): Return only events with a higher sequence.

        Returns:
            HistoryPageDAO: Ordered views with ``last_sequence`` and ``earlier_omitted``.

        Raises:
            DesktopRequestError: ``invalid_request``, ``session_not_found`` or
                ``history_unavailable`` as described by ``ensure_readable``, or when the
                window cannot be observed safely right now.
        """
        await self.ensure_readable(session_id=session_id)
        window: HistoryObservationWindowDAO = await self._load_window(session_id=session_id)
        if window.availability == "unavailable":
            raise DesktopRequestError(
                code="history_unavailable", message="Session history is not readable right now."
            )
        return self._page_after(session_id=session_id, window=window, after_sequence=after_sequence)

    async def describe_activity(self, *, session_id: str) -> SessionActivity:
        """Say whether the session's last run is still going.

        ``working`` when the last run lifecycle event in the window is ``run_started``;
        ``idle`` when it is terminal. With no run event in the window, ``idle`` only when
        the window holds the whole history: a truncated window may hide a run that started
        earlier, so that case is ``unknown``.

        Args:
            session_id (str): Canonical session id.

        Returns:
            SessionActivity: working, idle, or unknown.
        """
        window: HistoryObservationWindowDAO = await self._load_window(session_id=session_id)
        if window.availability == "unavailable":
            return "unknown"
        last_run: Optional[SessionHistoryEventDAO] = next(
            (event for event in reversed(window.events) if event.kind in _RUN_LIFECYCLE_KINDS),
            None,
        )
        if last_run is None:
            return "unknown" if window.truncated else "idle"
        return "working" if last_run.kind == "run_started" else "idle"

    async def follow(
        self,
        *,
        session_id: str,
        after_sequence: int,
        revision: Optional[str] = None,
    ) -> AsyncGenerator[HistoryFollowUpdateDAO, None]:
        """Yield history updates for one session until the follow fails or is cancelled.

        WHAT: Each tick first stats the events file. When its stamp equals the stamp of the
            last read, the tick ends there (114 §5.3, decision D15); a missing file is never
            read. Otherwise the tick reads the newest window and yields at most one update: a
            reset when the log was rewritten or a gap is visible, otherwise the events newer
            than the cursor. Unavailable ticks yield nothing, keep the cursor and keep no stamp,
            so the next tick reads again.
        WHO: The helper starts one task per subscription and forwards every yielded update.
            The desktop passes the revision of the page it read, so a compaction that happened
            between that read and this follow is announced as a reset.
        WHEN: The first tick runs immediately; later ticks run every ``poll_seconds``.
            The loop ends after one ``follow_failed`` update, or when the consumer stops
            iterating or cancels the task (stop_following or stdin EOF).

        Args:
            session_id (str): Canonical session id, already checked by ensure_readable.
            after_sequence (int): Sequence the renderer already has.
            revision (Optional[str], optional): Revision of the page that supplied
                ``after_sequence``. When given, the first tick compares its log generation
                with this one. Defaults to None, which skips that comparison.

        Yields:
            HistoryFollowUpdateDAO: history_events, history_reset or a final follow_failed.
        """
        cursor: _FollowCursor = _FollowCursor(sequence=after_sequence, revision=revision)
        while True:
            try:
                update: Optional[HistoryFollowUpdateDAO] = await self._follow_tick(
                    session_id=session_id, cursor=cursor
                )
            except OSError:
                yield HistoryFollowUpdateDAO.failed(
                    error=DesktopErrorDAO(
                        code="history_unavailable", message="Session history became unreadable."
                    )
                )
                return
            except Exception as error:  # noqa: BLE001 — a follow ends with one follow_failed, never raises
                log_error(msg="desktop history follow failed", e=error)
                yield HistoryFollowUpdateDAO.failed(
                    error=DesktopErrorDAO(
                        code="internal_error", message="Session history could not be followed."
                    )
                )
                return
            if update is not None:
                yield update
            await asyncio.sleep(self._poll_seconds)

    async def _follow_tick(
        self, *, session_id: str, cursor: _FollowCursor
    ) -> Optional[HistoryFollowUpdateDAO]:
        """Run one follow tick: skip it when the file is unchanged, else read and decide.

        The stamp is taken before the read, so a write during the read changes the next
        tick's stamp and is read then.

        Args:
            session_id (str): Canonical session id.
            cursor (_FollowCursor): Position of this follow; updated in place.

        Returns:
            Optional[HistoryFollowUpdateDAO]: The update to yield, or None when nothing is shown.

        Raises:
            OSError: The events file or its window cannot be read.
        """
        stamp: Optional[str] = await self._history_store.observation_stamp(session_id=session_id)
        if not cursor.needs_read(stamp=stamp):
            return None
        window: HistoryObservationWindowDAO = await self._load_window(session_id=session_id)
        self.window_reads += 1
        cursor.remember_read(stamp=stamp, window=window)
        return self._update_for(session_id=session_id, window=window, cursor=cursor)

    async def _load_window(self, *, session_id: str) -> HistoryObservationWindowDAO:
        """Observe the newest bounded window of the session's active log.

        Args:
            session_id (str): Canonical session id.

        Returns:
            HistoryObservationWindowDAO: Available, empty or unavailable window.
        """
        return await self._history_store.load_observation_window(
            session_id=session_id,
            max_bytes=HISTORY_WINDOW_MAX_BYTES,
            max_events=HISTORY_WINDOW_MAX_EVENTS,
        )

    def _update_for(
        self,
        *,
        session_id: str,
        window: HistoryObservationWindowDAO,
        cursor: _FollowCursor,
    ) -> Optional[HistoryFollowUpdateDAO]:
        """Decide what one follow tick tells the renderer, and move the cursor.

        Args:
            session_id (str): Canonical session id.
            window (HistoryObservationWindowDAO): The window observed on this tick.
            cursor (_FollowCursor): Position of this follow; updated in place.

        Returns:
            Optional[HistoryFollowUpdateDAO]: The update to yield, or None when nothing is shown.
        """
        if window.availability == "unavailable":
            return None
        rewritten: bool = cursor.observe_generation(revision=window.revision)
        if rewritten or cursor.misses_events_before(window=window):
            full_page: HistoryPageDAO = self._page_after(
                session_id=session_id, window=window, after_sequence=0
            )
            cursor.reset_to(sequence=full_page.last_sequence)
            return HistoryFollowUpdateDAO.reset_to(page=full_page)
        newer_page: HistoryPageDAO = self._page_after(
            session_id=session_id, window=window, after_sequence=cursor.sequence
        )
        cursor.advance_to(sequence=newer_page.last_sequence)
        if not newer_page.events:
            return None
        return HistoryFollowUpdateDAO.events_applied(page=newer_page)

    @staticmethod
    def _page_after(
        *,
        session_id: str,
        window: HistoryObservationWindowDAO,
        after_sequence: int,
    ) -> HistoryPageDAO:
        """Build the page of shown events newer than ``after_sequence`` from one window.

        Args:
            session_id (str): Canonical session id.
            window (HistoryObservationWindowDAO): Window that supplies the events.
            after_sequence (int): Exclusive lower bound on sequence.

        Returns:
            HistoryPageDAO: Shown views (tool file changes within the page budget), the highest
            sequence seen, and the omission flag.
        """
        newer: list[SessionHistoryEventDAO] = [
            event for event in window.events if event.sequence > after_sequence
        ]
        shown_views: list[HistoryEventViewDAO] = [
            view
            for view in (HistoryEventViewDAO.from_event(event=event) for event in newer)
            if view is not None
        ]
        views: list[HistoryEventViewDAO] = ToolFileChangeBudget.omit_changes_over_budget(
            views=shown_views, session_id=session_id
        )
        highest_seen: int = max((event.sequence for event in window.events), default=after_sequence)
        earlier_omitted: bool = window.truncated and bool(newer) and newer[0].sequence > after_sequence + 1
        return HistoryPageDAO(
            session_id=session_id,
            events=views,
            last_sequence=max(after_sequence, highest_seen),
            revision=window.revision,
            earlier_omitted=earlier_omitted,
        )


class _FollowCursor:
    """The position of one follow: the last sequence handed to the renderer and the log generation.

    One cursor belongs to one follow loop and is never shared between subscriptions.
    """

    def __init__(self, *, sequence: int, revision: Optional[str]) -> None:
        """Start the cursor at the sequence the renderer already has, in the generation it read.

        Args:
            sequence (int): Sequence of the last event the renderer holds.
            revision (Optional[str]): Revision of the page that supplied ``sequence``. None means
                no generation is known, so the first tick cannot report a rewrite.
        """
        self.sequence: int = sequence
        self._generation: Optional[str] = None if revision is None else _generation_of(revision=revision)
        self._read_stamp: Optional[str] = None
        """Stamp of the events file at the last usable window read; None until one happened."""

    def needs_read(self, *, stamp: Optional[str]) -> bool:
        """Return whether this tick must read the window.

        Args:
            stamp (Optional[str]): The events file's stamp now; None when the file is absent.

        Returns:
            bool: False for an absent file or a stamp equal to the last usable read's; else True.
        """
        return stamp is not None and stamp != self._read_stamp

    def remember_read(self, *, stamp: Optional[str], window: HistoryObservationWindowDAO) -> None:
        """Record the stamp of a window read, unless the window was unavailable.

        An unavailable window (the file changed during the read) keeps the old stamp, so the
        next tick reads again instead of skipping a state it never saw.

        Args:
            stamp (Optional[str]): Stamp taken just before the read.
            window (HistoryObservationWindowDAO): The window that read produced.
        """
        if window.availability != "unavailable":
            self._read_stamp = stamp

    def observe_generation(self, *, revision: str) -> bool:
        """Record the log generation of this tick and report whether it replaced the previous one.

        The store's revision is ``device:inode:size:mtime_ns:start``. Compaction writes a new
        file and renames it over the log, so a new device:inode means the log was rewritten.
        Appends keep the inode and change only size and mtime.

        Args:
            revision (str): Revision of the window observed on this tick.

        Returns:
            bool: True when the generation differs from the previous observed tick, or from the
                generation of the page the renderer read when no tick has run yet.
        """
        generation: str = _generation_of(revision=revision)
        rewritten: bool = self._generation is not None and generation != self._generation
        self._generation = generation
        return rewritten

    def advance_to(self, *, sequence: int) -> None:
        """Move the cursor forward to the highest sequence seen.

        Args:
            sequence (int): Highest sequence seen on this tick.
        """
        self.sequence = max(self.sequence, sequence)

    def misses_events_before(self, *, window: HistoryObservationWindowDAO) -> bool:
        """Return whether the window starts after the event the renderer needs next.

        A truncated window that begins beyond ``sequence + 1`` hides events the renderer never
        saw, so the follow must reset rather than append.

        Args:
            window (HistoryObservationWindowDAO): Window observed on this tick.

        Returns:
            bool: True when events between this cursor and the window are missing.
        """
        return window.truncated and bool(window.events) and window.events[0].sequence > self.sequence + 1

    def reset_to(self, *, sequence: int) -> None:
        """Set the cursor to the sequence of a freshly applied full page.

        Args:
            sequence (int): ``last_sequence`` of the page the renderer now holds.
        """
        self.sequence = sequence


def _generation_of(*, revision: str) -> str:
    """Return the file-generation part of a store revision.

    Args:
        revision (str): Store revision, ``device:inode:size:mtime_ns:start``.

    Returns:
        str: ``device:inode``, which changes only when the log file is replaced.
    """
    return ":".join(revision.split(":")[:2])


async def read_readable_metadata(
    *,
    history_store: FilesystemSessionHistoryStore,
    session_id: str,
) -> SessionHistoryMetadataDAO:
    """Read a session's session.json, naming each failure with a desktop wire error code.

    WHAT: The one place a desktop request id is checked and its metadata read. A non-canonical
        id, a missing file and an unreadable file each map to their own stable code.
    WHO: SessionHistoryReader.ensure_readable, before every page read and follow, and
        DesktopSettingsSender, before it builds a settings view.
    WHEN: Once per request that names a session.

    Args:
        history_store (FilesystemSessionHistoryStore): Store that owns session.json.
        session_id (str): Requested session id.

    Returns:
        SessionHistoryMetadataDAO: The saved metadata.

    Raises:
        DesktopRequestError: ``invalid_request`` for a non-canonical id,
            ``session_not_found`` when session.json is missing, and
            ``history_unavailable`` when it cannot be read or parsed.
    """
    if not is_canonical_session_id(session_id=session_id):
        raise DesktopRequestError(code="invalid_request", message="session_id must be a canonical UUID.")
    try:
        return await history_store.read_metadata(session_id=session_id)
    except FileNotFoundError as error:
        raise DesktopRequestError(code="session_not_found", message="No session has that id.") from error
    except (OSError, ValueError) as error:
        raise DesktopRequestError(
            code="history_unavailable", message="The session's metadata cannot be read."
        ) from error
