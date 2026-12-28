"""WorkflowProgressCoordinator — the sole TUI observation refresh owner (feature 94 a.3).

One instance per owning session schedules every workflow observation read: the
session-list snapshot and the bounded progress of one *wanted agent*. That is the
agent of the open dialog or, without a dialog, the previewed agent (spec 124); the
main app previews nothing. It owns one refresh timer, at most one in-flight read
task, the observation generation and the selected and previewed keys. It never owns,
cancels or signals agent execution; closing it stops observation only.

Presentation is behind the consumer-owned ``WorkflowProgressSink`` protocol,
implemented by ``WorkflowProgressUpdatesAdapter`` in
``src/tui/components/workflow_progress/adapters/workflow_progress.py`` and a recording fake in tests.
Reads go through ``WorkflowProgressSource`` (``DetachedWorkflowAppService`` in
production). The adapter owns screen references and saved viewports; this
coordinator owns scheduling and the wanted agent's identity only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Optional, Protocol, runtime_checkable

from src.tui.components.workflow_progress.events import (
    WorkflowProgressUpdate,
    SessionsUpdatedDAO,
    ProgressUpdatedDAO,
    DismissProgressDAO,
    MembershipRemovedDAO,
    ObservationFailedDAO,
)

from config.logger import log_error
from src.tui.workflows.dao import (
    SessionProgressSnapshotDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionSnapshotDAO,
)

__all__ = ["WorkflowProgressCoordinator", "WorkflowProgressSink", "WorkflowProgressSource"]

REFRESH_INTERVAL_SECONDS: float = 5.0
"""Observation cadence of the main app; the visualizer passes its own interval."""

_MAX_READS_PER_DRAIN: int = 2
"""Initial refresh plus at most one coalesced refresh before waiting for the next tick.
A changed wanted agent and a finished workflow's last read are read even beyond this limit."""


class WorkflowObservationTimer(Protocol):
    """Interval registration owned and stopped by the observation coordinator."""

    def stop(self) -> None:
        """Stop future interval callbacks when observation retires."""
        ...


class WorkflowProgressSource(Protocol):
    """Owner-scoped, read-only observation reads the coordinator schedules."""

    async def load_session_snapshot(self) -> WorkflowSessionSnapshotDAO:
        """Return current or explicitly stale retained session-list rows."""
        ...

    async def load_session_progress(self, *, key: WorkflowSessionKeyDAO) -> SessionProgressSnapshotDAO:
        """Return one member's bounded progress, a safe notice or a removal."""
        ...


@runtime_checkable
class WorkflowProgressSink(Protocol):
    """Typed observation delivery with explicit selection acceptance/refusal."""

    def open_progress(self, *, key: WorkflowSessionKeyDAO) -> bool:
        """Return whether selection was accepted; never discard this acknowledgement."""
        ...

    async def handle(self, *, event: WorkflowProgressUpdate) -> None:
        """Apply an observation update, propagating presentation failures."""
        ...

    async def reset(self) -> None:
        """Clear transient presentation while keeping borrowed dependencies."""
        ...

    async def close(self) -> None:
        """Join owned presentation without closing service or host."""
        ...


class WorkflowProgressCoordinator:
    """Coalesce owner-scoped observation; never cancel agent execution.

    Invariants: at most one timer (registered while following) and at most one drain
    task exist; every result is applied only if the generation and wanted agent
    captured before its read are still current; once closed, no method starts work.
    """

    def __init__(
        self,
        *,
        service: WorkflowProgressSource,
        sink: WorkflowProgressSink,
        schedule: Callable[[float, Callable[[], None]], WorkflowObservationTimer],
        refresh_interval_seconds: float = REFRESH_INTERVAL_SECONDS,
    ) -> None:
        """Bind one owner and its mounted presentation boundary without starting work.

        WHAT: Stores collaborators and empty scheduling state; no timer or task.
        WHO: SloTUI when it binds workflow observation to the current session.
        WHEN: Once per owning session (mount and each ``/new`` adoption).

        Args:
            service (WorkflowProgressSource): Current owner-scoped service.
            sink (WorkflowProgressSink): App adapter for panel/modal presentation.
            schedule (Callable[[float, Callable[[], None]], WorkflowObservationTimer]): Interval
                timer factory, invoked positionally as ``schedule(seconds, callback)``.
            refresh_interval_seconds (float, optional): Seconds between refreshes while
                following. Defaults to ``REFRESH_INTERVAL_SECONDS``.
        """
        self._service: WorkflowProgressSource = service
        self._sink: WorkflowProgressSink = sink
        self._schedule: Callable[[float, Callable[[], None]], WorkflowObservationTimer] = schedule
        self._refresh_interval_seconds: float = refresh_interval_seconds
        self._started: bool = False
        self._timer: Optional[WorkflowObservationTimer] = None
        self._task: Optional[asyncio.Task[None]] = None
        # Agent of the open dialog; it is read instead of the previewed agent.
        self._selected: Optional[WorkflowSessionKeyDAO] = None
        self._previewed: Optional[WorkflowSessionKeyDAO] = None
        # True from a change of the wanted agent until the next read begins. Comparing keys
        # would miss A -> B -> A during one read of A, whose result is already discarded.
        self._wanted_agent_changed: bool = False
        # True from ``request_last_read`` until the next read begins: that read is made even
        # when the running drain has used its two reads, because the timer is stopped by then.
        self._last_read_wanted: bool = False
        # Bumped on every select/preview/minimize/close; a read applies only if unchanged.
        self._generation: int = 0
        self._presentation_revision: int = 0
        self._presentation_lock: asyncio.Lock = asyncio.Lock()
        self._paint_task: Optional[asyncio.Task[None]] = None
        self._close_task: Optional[asyncio.Task[None]] = None
        # True while a refresh was requested but not yet started by the drain.
        self._pending: bool = False
        self._closed: bool = False
        # (key, execution_id or dispatch_id) whose terminal source was fully read.
        self._terminal_read: Optional[tuple[WorkflowSessionKeyDAO, str]] = None

    @property
    def _wanted_agent(self) -> Optional[WorkflowSessionKeyDAO]:
        """Return the agent whose progress is read: the open dialog's, else the previewed one."""
        return self._selected if self._selected is not None else self._previewed

    def start(self, *, following: bool = True) -> None:
        """Request an immediate read, once, and refresh on a timer if following.

        WHO: The owning app after mount, right after constructing the coordinator.
        WHEN: Once per coordinator; later calls and calls after close are no-ops.

        Args:
            following (bool, optional): Whether to register the refresh timer. Defaults to True.
        """
        if self._closed or self._started:
            return
        self._started = True
        if following:
            self._start_timer()
        self.request_refresh()

    def set_following(self, *, following: bool) -> None:
        """Start or stop refreshing on the timer; repeating the current state does nothing.

        WHAT: Starting registers the timer and reads at once. Stopping only stops the
            timer: a read in progress finishes and paints.
        WHO: The visualizer, for its follow key and when its workflow finishes.
        WHEN: After ``start``; calls before it or after close are no-ops.

        Args:
            following (bool): Whether to refresh on the timer from now on.
        """
        if self._closed or not self._started:
            return
        if not following:
            self._stop_timer()
            return
        if self._timer is not None:
            return
        self._start_timer()
        self.request_refresh()

    def preview(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Read this agent's progress whenever no dialog is open.

        WHAT: Without a dialog, discards any read in progress and reads ``key``. Behind
            an open dialog the key is only remembered until the dialog closes.
        WHO: The visualizer when the highlighted row changes; the main app never calls it.
        WHEN: Any time before close; previewing the same key again does nothing.

        Args:
            key (WorkflowSessionKeyDAO): Agent to preview.
        """
        if self._closed or key == self._previewed:
            return
        self._previewed = key
        if self._selected is None:
            self._read_changed_wanted_agent()

    def _read_changed_wanted_agent(self) -> None:
        """Discard results for the earlier wanted agent and request a read of the current one."""
        self._generation += 1
        self._terminal_read = None
        self._wanted_agent_changed = True
        self.request_refresh()

    def _return_to_preview(self) -> None:
        """Drop the dialog's agent and read the previewed one again; without a preview read nothing."""
        self._selected = None
        if self._previewed is not None:
            self._read_changed_wanted_agent()
            return
        self._generation += 1
        self._terminal_read = None

    def select(self, *, key: WorkflowSessionKeyDAO) -> bool:
        """Replace observation after the app accepts a list activation.

        WHAT: Asks the sink to open the view; on acceptance invalidates in-flight
            results, adopts ``key``, clears terminal suppression (reopen always
            reads afresh) and requests an immediate read.
        WHO: SloTUI's ``SessionSelected`` handler.
        WHEN: On each Enter or click on a list row.

        Args:
            key (WorkflowSessionKeyDAO): Exact owner-scoped selected key.

        Returns:
            bool: Whether the view was accepted and observation now follows ``key``.
        """
        if self._closed or not self._sink.open_progress(key=key):
            return False
        self._selected = key
        self._read_changed_wanted_agent()
        return True

    async def dismiss_progress(self) -> None:
        """Invalidate any in-flight paint, return to the preview and let the sink dismiss.

        WHO: SloTUI for Escape/Minimize and for a same-key incarnation change; the
            coordinator itself when the selected member is removed.
        WHEN: Before the sink dismisses the view, so no late result can paint it.
        """
        if self._closed:
            return
        self._return_to_preview()
        await self._sink.handle(event=DismissProgressDAO())

    def invalidate_selection(self) -> None:
        """Invalidate an incarnation synchronously before the sink releases its view.

        Called by the app during list delivery; does not reenter the sink lock. A
        previewed agent is read again.
        """
        self._return_to_preview()

    def request_refresh(self) -> None:
        """Coalesce timer, lifecycle and open requests while one bounded read runs.

        WHO: The refresh timer, ``select``, ``preview``, ``start`` and SloTUI lifecycle
            events (child lifecycle, dispatch start, typed dismiss/resume).
        WHEN: Any time before close; at most one drain task exists.
        """
        if self._closed:
            return
        self._pending = True
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._drain())

    def request_last_read(self) -> None:
        """Read once more even if the running drain has reached its limit of two reads.

        WHAT: Marks one read as owed and requests a refresh. A workflow's end can be
            reported shortly before its last transcript lines are on disk, and after
            the end no timer ticks, so this read must not be dropped by the limit.
        WHO: The visualizer, right after it notices that its workflow finished.
        WHEN: Any time before close; after close it does nothing.
        """
        if self._closed:
            return
        self._last_read_wanted = True
        self.request_refresh()

    async def close(self) -> None:
        """Stop and join observation before the app replaces or unmounts its session.

        WHAT: Marks closed and invalidates the generation before stopping the
            timer, then cancels and awaits the drain task. A cancelled off-loop
            leaf read may finish in its thread; its result is discarded.
        WHO: SloTUI teardown, before ``service.close`` and ``sink.close``.
        WHEN: On ``/new`` adoption and on unmount; idempotent.
        """
        if self._close_task is None:
            self._closed = True
            self._generation += 1
            self._presentation_revision += 1
            self._selected = None
            self._pending = False
            self._close_task = asyncio.create_task(self._close_observation())
        await self._join_paint(task=self._close_task)

    async def _close_observation(self) -> None:
        """Stop the timer, join the drain, then cross the final paint barrier."""
        self._stop_timer()
        task: Optional[asyncio.Task[None]] = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self._presentation_lock:
            pass

    def _start_timer(self) -> None:
        """Register the sole interval timer."""
        self._timer = self._schedule(self._refresh_interval_seconds, self.request_refresh)

    def _stop_timer(self) -> None:
        """Stop and forget the interval timer, if one was registered."""
        if self._timer is None:
            return
        self._timer.stop()
        self._timer = None

    async def _drain(self) -> None:
        """Run requested refreshes serially: at most two, plus one per change of the wanted agent.

        WHAT: Requests arriving during a read set ``_pending``; after two reads any
            remaining request is dropped until the next scheduled tick, so slow
            reads never become a busy loop. A changed wanted agent is always read,
            because without a timer no tick would correct the view; so is a finished
            workflow's last read, for which no tick follows either. Each pass clears
            the flags first, so a failing read cannot loop. Unexpected errors are
            reported once per refresh through the sink; cancellation propagates to ``close``.
        """
        reads: int = 0
        while not self._closed and (
            self._wanted_agent_changed
            or self._last_read_wanted
            or (self._pending and reads < _MAX_READS_PER_DRAIN)
        ):
            self._pending = False
            self._wanted_agent_changed = False
            self._last_read_wanted = False
            reads += 1
            await self._refresh_reporting_failure()
        self._pending = False

    async def _refresh_reporting_failure(self) -> None:
        """Run one refresh; translate an unexpected error into the fixed sink notice."""
        try:
            await self._refresh_current_view()
        except Exception:  # noqa: BLE001 - top-level boundary of one observation refresh
            log_error(msg="workflow_observation_refresh_failed")
            if not self._closed:
                await self._sink.handle(event=ObservationFailedDAO())

    async def apply_local_snapshot(self, *, snapshot: WorkflowSessionSnapshotDAO) -> bool:
        """Paint committed local visibility without waiting for observation reads.

        Args:
            snapshot: Current service projection.
        Returns:
            bool: Whether this presentation revision painted successfully.
        """
        if self._closed:
            return False
        self._generation += 1
        self._presentation_revision += 1
        return await self._paint_sessions(snapshot=snapshot, generation=self._presentation_revision)

    async def _paint_sessions(self, *, snapshot: WorkflowSessionSnapshotDAO, generation: int) -> bool:
        """Serialize list paint and join shielded panel work before releasing ownership."""
        async with self._presentation_lock:
            if self._closed or generation != self._presentation_revision:
                return False
            self._paint_task = asyncio.create_task(
                self._sink.handle(event=SessionsUpdatedDAO(snapshot=snapshot))
            )
            try:
                await self._join_paint(task=self._paint_task)
            finally:
                self._paint_task = None
            if self._closed or generation != self._presentation_revision:
                return False
            key = self._selected
            if key is not None and not any(row.key == key for row in snapshot.rows):
                await self._close_removed(key=key)
            return True

    @staticmethod
    async def _join_paint(*, task: asyncio.Task[None]) -> None:
        """Join a started sink operation even across repeated caller cancellation."""
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        if cancelled:
            if not task.cancelled():
                task.exception()
            raise asyncio.CancelledError()
        task.result()

    async def _refresh_current_view(self) -> None:
        """Read the list, paint it, then refresh the wanted agent captured before the read."""
        generation: int = self._generation
        presentation_revision: int = self._presentation_revision
        key: Optional[WorkflowSessionKeyDAO] = self._wanted_agent
        sessions: WorkflowSessionSnapshotDAO = await self._service.load_session_snapshot()
        if self._closed or presentation_revision != self._presentation_revision:
            return
        painted = await self._paint_sessions(snapshot=sessions, generation=presentation_revision)
        if not painted or key is None or generation != self._generation:
            return
        await self._refresh_member(key=key, generation=generation, sessions=sessions)

    async def _refresh_member(
        self,
        *,
        key: WorkflowSessionKeyDAO,
        generation: int,
        sessions: WorkflowSessionSnapshotDAO,
    ) -> None:
        """Read the wanted agent unless its row is missing or its terminal source was fully read.

        Only a previewed agent can miss its row here: painting the same list already
        closed a dialog whose row disappeared.

        Args:
            key (WorkflowSessionKeyDAO): Wanted agent captured before the list read.
            generation (int): Generation captured before the list read.
            sessions (WorkflowSessionSnapshotDAO): Service's retained or fresh rows.
        """
        row = next((row for row in sessions.rows if row.key == key), None)
        if row is None:
            return
        identity: tuple[WorkflowSessionKeyDAO, str] = (key, row.execution_id or row.dispatch_id)
        if self._terminal_read == identity and row.availability == "available":
            return
        await self._refresh_selected(key=key, generation=generation)

    async def _refresh_selected(self, *, key: WorkflowSessionKeyDAO, generation: int) -> None:
        """Apply progress only while the agent that initiated the read is still wanted.

        Args:
            key (WorkflowSessionKeyDAO): Captured row identity.
            generation (int): Generation captured before the list read.
        """
        snapshot: SessionProgressSnapshotDAO = await self._service.load_session_progress(key=key)
        if self._closed or generation != self._generation or key != self._wanted_agent:
            return
        if snapshot.membership_removed:
            if key == self._selected:  # A removed previewed agent is skipped.
                await self._close_removed(key=key)
            return
        await self._sink.handle(event=ProgressUpdatedDAO(snapshot=snapshot))
        if not self._closed and generation == self._generation and key == self._wanted_agent:
            self._remember_final_read(key=key, snapshot=snapshot)

    async def _close_removed(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Minimize first (invalidating paint), then let the sink forget the key.

        Args:
            key (WorkflowSessionKeyDAO): Selection no longer in the owner's list.
        """
        await self.dismiss_progress()
        await self._sink.handle(event=MembershipRemovedDAO(key=key))

    def _remember_final_read(
        self, *, key: WorkflowSessionKeyDAO, snapshot: SessionProgressSnapshotDAO
    ) -> None:
        """Suppress further transcript reads after a complete final read of a known execution.

        A legacy result without execution or dispatch identity is never
        suppressed, because an empty identity cannot tell executions apart.

        Args:
            key (WorkflowSessionKeyDAO): Agent that was read.
            snapshot (SessionProgressSnapshotDAO): Result just painted.
        """
        identity: str = snapshot.execution_id or snapshot.dispatch_id
        if snapshot.final_read_complete and identity:
            self._terminal_read = (key, identity)
