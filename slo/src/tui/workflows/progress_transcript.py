"""ProgressTranscript — paint one agent's progress without losing the reader's place (feature 124 a.1).

``ProgressLog`` is a non-wrapping, manually followed ``RichLog`` that counts user
navigation, so a delayed post-layout restoration can tell that the reader moved since
the paint that scheduled it. ``ProgressTranscript`` adds the painting rules: append only
new entries, rebuild when earlier ones changed, and restore the reader's position after
layout. It never reads files and does not decide which agent is shown; its owner does.
"""

from __future__ import annotations

from typing import Optional

from textual import events
from textual.message import Message
from textual.reactive import var
from textual.scrollbar import ScrollDown, ScrollLeft, ScrollRight, ScrollTo, ScrollUp
from textual.widgets import RichLog

from src.tui.workflows.dao import ProgressViewportDAO, SessionProgressSnapshotDAO
from src.tui.workflows.transcript_renderer import WorkflowTranscriptRenderer

__all__ = ["PROGRESS_RESET_VIEW_NOTICE", "ProgressLog", "ProgressTranscript"]

PROGRESS_RESET_VIEW_NOTICE: str = "Progress view reset; earlier position unavailable"
"""Shown after a non-append repaint until the reader next navigates."""


class ProgressLog(RichLog):
    """Track user navigation before native RichLog scrolling.

    ``navigation_revision`` increments synchronously before native handling of
    every local key, mouse-down, wheel and scrollbar message, so it advances even
    when the resulting offset is unchanged. Programmatic scrolling never touches
    it. It is a non-refreshing reactive so its owner can watch it.
    """

    navigation_revision: var[int] = var(0, init=False)

    class LayoutChanged(Message):
        """The log was resized, so a restore clamped by earlier layout may now land."""

    def __init__(self, *, id: str) -> None:
        """Build a non-wrapping, manually followed log.

        Args:
            id (str): Widget ID its owner styles and queries it by.
        """
        # Markdown must fit narrow modals rather than RichLog's default 78-cell floor.
        # Plain tool output remains unwrapped and horizontally scrollable.
        super().__init__(min_width=1, wrap=False, markup=False, auto_scroll=False, id=id)

    def on_resize(self, event: events.Resize) -> None:
        """Render deferred lines natively, then report the new layout.

        Args:
            event (events.Resize): Native resize event.
        """
        super().on_resize(event)
        self.post_message(self.LayoutChanged())

    async def _on_key(self, event: events.Key) -> None:
        """Invalidate restoration before Textual handles a local key.

        Args:
            event (events.Key): Native local key event.
        """
        self.navigation_revision += 1
        await super()._on_key(event)

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        """Invalidate restoration before native mouse navigation.

        Args:
            event (events.MouseDown): Native mouse event.
        """
        self.navigation_revision += 1
        await super()._on_mouse_down(event)

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        """Preserve user upward navigation across pending layout work.

        Args:
            event (events.MouseScrollUp): Native wheel event.
        """
        self.navigation_revision += 1
        super()._on_mouse_scroll_up(event)

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        """Preserve user downward navigation across pending layout work.

        Args:
            event (events.MouseScrollDown): Native wheel event.
        """
        self.navigation_revision += 1
        super()._on_mouse_scroll_down(event)

    def _on_mouse_scroll_left(self, event: events.MouseScrollLeft) -> None:
        """Preserve user leftward wheel panning across pending layout work.

        Args:
            event (events.MouseScrollLeft): Native horizontal wheel event.
        """
        self.navigation_revision += 1
        super()._on_mouse_scroll_left(event)

    def _on_mouse_scroll_right(self, event: events.MouseScrollRight) -> None:
        """Preserve user rightward wheel panning across pending layout work.

        Args:
            event (events.MouseScrollRight): Native horizontal wheel event.
        """
        self.navigation_revision += 1
        super()._on_mouse_scroll_right(event)

    # Scrollbars stop their own mouse-down, then post these messages to this log
    # for every click and drag step; only user scrollbar input produces them.

    def _on_scroll_to(self, message: ScrollTo) -> None:
        """Count a scrollbar drag step before it moves the log.

        Args:
            message (ScrollTo): Scrollbar drag message.
        """
        self.navigation_revision += 1
        super()._on_scroll_to(message)

    def _on_scroll_up(self, event: ScrollUp) -> None:
        """Count a scrollbar page-up click before it moves the log.

        Args:
            event (ScrollUp): Scrollbar message.
        """
        self.navigation_revision += 1
        super()._on_scroll_up(event)

    def _on_scroll_down(self, event: ScrollDown) -> None:
        """Count a scrollbar page-down click before it moves the log.

        Args:
            event (ScrollDown): Scrollbar message.
        """
        self.navigation_revision += 1
        super()._on_scroll_down(event)

    def _on_scroll_left(self, event: ScrollLeft) -> None:
        """Count a horizontal scrollbar click before it moves the log.

        Args:
            event (ScrollLeft): Scrollbar message.
        """
        self.navigation_revision += 1
        super()._on_scroll_left(event)

    def _on_scroll_right(self, event: ScrollRight) -> None:
        """Count a horizontal scrollbar click before it moves the log.

        Args:
            event (ScrollRight): Scrollbar message.
        """
        self.navigation_revision += 1
        super()._on_scroll_right(event)


class ProgressTranscript(ProgressLog):
    """Paint one agent's progress incrementally and keep the reader's position.

    Invariants: content is painted only from readable snapshots; a repaint keeps
    existing lines only for an exact same-source entry prefix; a scheduled
    restoration applies only if no newer paint and no user navigation happened.
    """

    class ResetNoticeChanged(Message):
        """The reset notice appeared or disappeared."""

    def __init__(self, *, id: str, viewport: ProgressViewportDAO) -> None:
        """Start empty, with the position to restore once content lands.

        Args:
            id (str): Widget ID its owner styles and queries it by.
            viewport (ProgressViewportDAO): Saved position or initial tail intent.
        """
        super().__init__(id=id)
        # Used for the first paint that has content; later paints capture live.
        self._initial_viewport: Optional[ProgressViewportDAO] = viewport
        self._painted_snapshot: Optional[SessionProgressSnapshotDAO] = None
        self._paint_revision: int = 0
        # A restore that layout clamped (for example, before wide lines were laid
        # out), kept until it lands, the reader navigates, or it is superseded.
        self._pending_restore: Optional[ProgressViewportDAO] = None
        self._pending_navigation: int = 0
        # Navigation revision at which the reset notice appeared; None when hidden.
        self._reset_notice_navigation: Optional[int] = None

    def on_mount(self) -> None:
        """Watch the reader's navigation and the layout changes that can land a clamped restore."""
        self.watch(self, "navigation_revision", self._hide_reset_notice, init=False)
        self.watch(self, "virtual_size", self._retry_pending_restore, init=False)
        self.watch(self, "show_horizontal_scrollbar", self._retry_pending_restore, init=False)
        self.watch(self, "show_vertical_scrollbar", self._retry_pending_restore, init=False)

    def on_progress_log_layout_changed(self, _message: ProgressLog.LayoutChanged) -> None:
        """Retry a clamped restore once the log has been laid out again.

        Args:
            _message (ProgressLog.LayoutChanged): Resize notification from the log.
        """
        self._retry_pending_restore()

    def apply_snapshot(self, *, snapshot: SessionProgressSnapshotDAO) -> None:
        """Append or rebuild the entries, only when a readable snapshot changed them.

        WHAT: Stale or unavailable snapshots keep the painted content and position;
            the same revision writes nothing.
        WHO: The transcript's owner, for the one agent this transcript shows.
        WHEN: On every validated progress delivery while the transcript is mounted.

        Args:
            snapshot (SessionProgressSnapshotDAO): Bounded public progress result.
        """
        if not snapshot.is_readable:
            return
        previous: Optional[SessionProgressSnapshotDAO] = self._painted_snapshot
        self._painted_snapshot = snapshot
        if previous is not None and previous.revision == snapshot.revision:
            return
        viewport: ProgressViewportDAO = self._delivery_viewport()
        self._paint_entries(previous=previous, snapshot=snapshot)
        self._schedule_restore(viewport=viewport)

    def rewrap(self) -> None:
        """Write the painted entries again at the width of the next layout.

        Text is wrapped when it is written, so an owner calls this just before it changes
        the transcript's size. The reader's position is captured now. Before the first
        paint there is nothing to write again.
        """
        if self._painted_snapshot is None:
            return
        self.call_after_refresh(self._rewrap_log, viewport=self._delivery_viewport())

    def _rewrap_log(self, *, viewport: ProgressViewportDAO) -> None:
        """Write the painted entries again at the log's current width.

        Args:
            viewport (ProgressViewportDAO): Reader's position before the size changed.
        """
        if not self.is_live or self._painted_snapshot is None:
            return
        self.clear()
        for entry in self._painted_snapshot.entries:
            WorkflowTranscriptRenderer.write_entry(log=self, entry=entry)
        self._schedule_restore(viewport=viewport)

    def capture_viewport(self) -> ProgressViewportDAO:
        """Return the reader's current offsets and whether they follow the end.

        Returns:
            ProgressViewportDAO: Current position, independent of execution.
        """
        return ProgressViewportDAO.capture(log=self)

    @property
    def is_reset_notice_visible(self) -> bool:
        """Return whether a rebuild lost the reader's place and they have not navigated since."""
        return self._reset_notice_navigation is not None

    @property
    def is_live(self) -> bool:
        """Return whether the transcript is mounted and still attached to the app.

        Textual 8 keeps ``is_mounted`` True after a widget is removed, so delayed
        callbacks also require ``is_attached``.
        """
        return self.is_mounted and self.is_attached

    def _delivery_viewport(self) -> ProgressViewportDAO:
        """Choose the position to restore: saved intent until content first lands, else live.

        Returns:
            ProgressViewportDAO: Saved viewport while the log is still empty, else the
                reader's position captured right now.
        """
        if self._initial_viewport is not None and not self.lines:
            return self._initial_viewport
        if self._pending_restore is not None and self._pending_navigation == self.navigation_revision:
            # The live offsets are only a clamp of the saved position, not the reader's.
            return self._pending_restore
        return self.capture_viewport()

    def _paint_entries(
        self,
        *,
        previous: Optional[SessionProgressSnapshotDAO],
        snapshot: SessionProgressSnapshotDAO,
    ) -> None:
        """Preserve existing lines only for an exact same-source entry prefix.

        WHAT: An exact prefix appends only the new entries. A growing last entry
            (live streaming text) rewrites the log silently: earlier lines are
            identical, so the restored offset still shows the same content. Any
            other change (new source, edited or evicted earlier entries) rebuilds
            and shows the fixed reset notice.

        Args:
            previous (Optional[SessionProgressSnapshotDAO]): Last painted content.
            snapshot (SessionProgressSnapshotDAO): New bounded entries.
        """
        kept: int = len(previous.entries) if previous is not None else 0
        if previous is not None and not self._extends(previous=previous, snapshot=snapshot):
            self.clear()
            self._show_reset_notice(previous=previous, snapshot=snapshot)
            kept = 0
        for entry in snapshot.entries[kept:]:
            WorkflowTranscriptRenderer.write_entry(log=self, entry=entry)
        if snapshot.entries:
            self._initial_viewport = None

    @staticmethod
    def _extends(*, previous: SessionProgressSnapshotDAO, snapshot: SessionProgressSnapshotDAO) -> bool:
        """Return whether ``snapshot`` keeps every painted entry of the same source.

        Args:
            previous (SessionProgressSnapshotDAO): Last painted content.
            snapshot (SessionProgressSnapshotDAO): New bounded entries.

        Returns:
            bool: True for an exact same-source prefix (append only).
        """
        count: int = len(previous.entries)
        same_source: bool = previous.source_generation == snapshot.source_generation
        return same_source and snapshot.entries[:count] == previous.entries

    def _show_reset_notice(
        self,
        *,
        previous: SessionProgressSnapshotDAO,
        snapshot: SessionProgressSnapshotDAO,
    ) -> None:
        """Show the fixed reset notice unless the rebuild only grew the last entry.

        Args:
            previous (SessionProgressSnapshotDAO): Content before the rebuild.
            snapshot (SessionProgressSnapshotDAO): Content being painted.
        """
        if not previous.entries or self._grows_last_entry(previous=previous, snapshot=snapshot):
            return
        self._reset_notice_navigation = self.navigation_revision
        self.post_message(self.ResetNoticeChanged())

    @staticmethod
    def _grows_last_entry(
        *, previous: SessionProgressSnapshotDAO, snapshot: SessionProgressSnapshotDAO
    ) -> bool:
        """Return whether only the last painted entry changed, within the same source.

        Args:
            previous (SessionProgressSnapshotDAO): Nonempty last painted content.
            snapshot (SessionProgressSnapshotDAO): Content being painted.

        Returns:
            bool: True when every earlier entry is unchanged and the last still exists.
        """
        stable: int = len(previous.entries) - 1
        same_source: bool = previous.source_generation == snapshot.source_generation
        return (
            same_source
            and len(snapshot.entries) > stable
            and snapshot.entries[:stable] == previous.entries[:stable]
        )

    def _hide_reset_notice(self, revision: int) -> None:
        """Drop the reset notice once the reader navigates after it appeared.

        Args:
            revision (int): New navigation revision.
        """
        if self._reset_notice_navigation is None or revision == self._reset_notice_navigation:
            return
        self._reset_notice_navigation = None
        self.post_message(self.ResetNoticeChanged())

    def _schedule_restore(self, *, viewport: ProgressViewportDAO) -> None:
        """Queue one layout-aware restoration for the current paint/navigation.

        Args:
            viewport (ProgressViewportDAO): Position captured immediately before paint.
        """
        self._paint_revision += 1
        self._pending_restore = None
        self.call_after_refresh(
            self._restore_if_current,
            revision=self._paint_revision,
            navigation=self.navigation_revision,
            viewport=viewport,
        )

    def _restore_if_current(self, *, revision: int, navigation: int, viewport: ProgressViewportDAO) -> None:
        """Let user navigation and newer paints win over delayed layout callbacks.

        A restore clamped by layout that has not settled yet stays pending; the
        log's next resize or content-size change retries it.

        Args:
            revision (int): Paint generation that scheduled restoration.
            navigation (int): User-navigation generation captured at paint.
            viewport (ProgressViewportDAO): Old offsets and tail-follow intent.
        """
        if not self.is_live or revision != self._paint_revision:
            return
        if navigation != self.navigation_revision:
            return
        if not viewport.restore(log=self):
            self._pending_restore = viewport
            self._pending_navigation = navigation

    def _retry_pending_restore(self) -> None:
        """Land a pending restore after layout changed, unless the reader navigated."""
        viewport: Optional[ProgressViewportDAO] = self._pending_restore
        if viewport is None or not self.is_live:
            return
        if self._pending_navigation != self.navigation_revision:
            self._pending_restore = None
            return
        if viewport.restore(log=self):
            self._pending_restore = None
