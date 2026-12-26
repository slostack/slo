"""SessionProgressScreen — read one workflow session without losing your place (feature 94 a.3).

A native Textual ``ModalScreen`` that paints one selected session's bounded
public progress. It owns display state only: the reader's viewport, the last
painted snapshot and semantic messages. It never reads files, never owns or
cancels execution, and never decides scrolling from execution state. The app's
progress sink pushes it, delivers coordinator-validated snapshots and dismisses
it; ``Minimized`` and ``AbortRequested`` are intents the app routes.

``ProgressLog`` is private to this screen: a non-wrapping, manually followed
``RichLog`` that counts user navigation so a delayed post-layout restoration can
tell that the reader moved since the paint that scheduled it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, ClassVar, Literal, Optional

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.reactive import var
from textual.screen import ModalScreen
from textual.scrollbar import ScrollDown, ScrollLeft, ScrollRight, ScrollTo, ScrollUp
from textual.widgets import Button, RichLog, Static

from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.slo_agent.history.transcript import TranscriptEntryDAO
from src.tui.sidebar.editor import SidebarEditor, sidebar_key_hint
from src.tui.sidebar.transcript_pane import SidebarTranscriptPane
from src.tui.workflows.dao import (
    ChildAbortTargetDAO,
    ProgressViewportDAO,
    SessionProgressHeaderDAO,
    SessionProgressSnapshotDAO,
    SidebarPhase,
    SidebarViewDAO,
    WorkflowSessionKeyDAO,
)
from src.tui.workflows.transcript_renderer import WorkflowTranscriptRenderer

if TYPE_CHECKING:
    from src.tui.components.agent_composer.component import AgentComposerComponent

__all__ = ["PROGRESS_RESET_VIEW_NOTICE", "ProgressLog", "SessionProgressScreen"]

# Status word -> (glyph, theme token). Glyphs match the sub-agent fleet rows.
_STATUS_BADGES: dict[str, tuple[str, str]] = {
    "running": ("◍", "accent"),
    "completed": ("●", "success"),
    "failed": ("✕", "status-error"),
    "aborted": ("✕", "status-error"),
}
_STATUS_FALLBACK: tuple[str, str] = ("·", "text-muted")

PROGRESS_RESET_VIEW_NOTICE: str = "Progress view reset; earlier position unavailable"
"""Shown after a non-append repaint until the reader next navigates."""

NAVIGATION_HINT: str = "↑↓ scroll · ←→ pan · PgUp/PgDn · End latest · Esc minimize · Ctrl+F full screen"
"""Fixed keyboard hint painted under the log."""

SIDEBAR_LIVE_HINT: str = "↑↓ scroll · ←→ pan · PgUp/PgDn · End latest · Ctrl+F full screen"
"""Scrolling hint of a live sidebar; what Enter and Escape do is the key hint above the editor."""

SIDEBAR_IDLE_INTERRUPT_HINT: str = "Press Esc to end the sidebar."
"""Shown when Ctrl+C reaches a sidebar that has no turn to stop."""

SIDEBAR_HISTORY_HINT: str = (
    "↑↓ scroll · ←→ pan · PgUp/PgDn · End latest · Esc close history · Ctrl+F full screen"
)
"""Keyboard hint of a read-only sidebar reread."""

SEND_LABEL: str = "Send to parent"
RETRY_SEND_LABEL: str = "Retry send to parent"
"""Labels of the one live-sidebar send control (118.a.3)."""

SIDEBAR_PREPARING_NOTICE: str = "Preparing sidebar…"
"""Shown by a live sidebar view until its first snapshot arrives."""

_UNKNOWN_MODEL: str = "Unavailable"
"""Painted after ``Model ·`` when no verified model is known."""

_UNKNOWN_VALUE: str = "—"
"""Painted when a header value (parent, task summary) is unknown."""

_READABLE_AVAILABILITY: frozenset[str] = frozenset({"available", "empty"})
"""Snapshot availabilities whose entries are authoritative content to paint."""


class ProgressLog(RichLog):
    """Track user navigation before native RichLog scrolling.

    ``navigation_revision`` increments synchronously before native handling of
    every local key, mouse-down, wheel and scrollbar message, so it advances even
    when the resulting offset is unchanged. Programmatic scrolling never touches
    it. It is a non-refreshing reactive so the screen can watch it.
    """

    navigation_revision: var[int] = var(0, init=False)

    class LayoutChanged(Message):
        """The log was resized, so a restore clamped by earlier layout may now land."""

    def __init__(self) -> None:
        """Build the screen's non-wrapping, manually followed log."""
        # Markdown must fit narrow modals rather than RichLog's default 78-cell floor.
        # Plain tool output remains unwrapped and horizontally scrollable.
        super().__init__(min_width=1, wrap=False, markup=False, auto_scroll=False, id="session-log")

    def on_resize(self, event: events.Resize) -> None:
        """Render deferred lines natively, then report the new layout to the screen.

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


class SessionProgressScreen(ModalScreen[None]):
    """Present one selected session; emit intent without owning execution.

    Invariants: content is painted only from readable snapshots; a repaint keeps
    existing lines only for an exact same-source entry prefix; a scheduled
    restoration applies only if no newer paint and no user navigation happened.
    """

    CSS_PATH = "session_progress_screen.tcss"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(key="escape", action="minimize", description="Minimize", priority=True),
        # Priority, so it also works while an editor in this view holds focus.
        Binding(key="ctrl+f", action="toggle_full_screen", description="full screen", priority=True),
        # Textual ignores the app's bindings while a modal is open, so a sidebar repeats the
        # transcript keys it needs; ``check_action`` leaves them off in workflow views.
        Binding(key="ctrl+o", action="toggle_details", description="expand/collapse all"),
        Binding(key="ctrl+shift+c", action="copy_visible_text", description="copy", show=False),
        Binding(key="meta+c", action="copy_visible_text", description="copy", show=False),
        Binding(key="ctrl+shift+m", action="copy_raw_markdown", description="copy raw markdown", show=False),
        Binding(key="meta+shift+m", action="copy_raw_markdown", description="copy raw markdown", show=False),
    ]
    _SIDEBAR_ACTIONS: ClassVar[frozenset[str]] = frozenset(
        {"toggle_details", "copy_visible_text", "copy_raw_markdown"}
    )
    # Below 80 columns the action buttons stack (see the adjacent TCSS).
    HORIZONTAL_BREAKPOINTS = [
        (0, "-progress-narrow"),
        (80, "-progress-wide"),
    ]
    # Height tiers budget the agent composer so it fits beside the log rows,
    # replacing the app's list-oriented tiers on this screen: a full composer
    # (14 rows) fits from 35 rows; below that the adjacent TCSS compacts it.
    VERTICAL_BREAKPOINTS = [
        (0, "-progress-short"),
        (24, "-progress-medium"),
        (35, "-progress-tall"),
    ]

    class Minimized(Message):
        """Tell the app to close this screen's observation without stopping execution."""

        def __init__(self, *, screen: SessionProgressScreen) -> None:
            """Capture the emitting screen so a queued intent cannot affect its successor."""
            super().__init__()
            self.screen = screen

    class AbortRequested(Message):
        """Carry the immutable confirmation target to the app-owned sink."""

        def __init__(self, *, target: ChildAbortTargetDAO, screen: SessionProgressScreen) -> None:
            """Capture identity when the operator chooses Abort.

            Args:
                target (ChildAbortTargetDAO): Exact current run/incarnation.
                screen (SessionProgressScreen): Emitting instance; stale intents cannot affect a successor.
            """
            super().__init__()
            self.target: ChildAbortTargetDAO = target
            self.screen = screen

    class SidebarPromptSubmitted(Message):
        """Carry one local sidebar question; the owner decides whether it is admitted."""

        def __init__(self, *, screen: SessionProgressScreen, key: WorkflowSessionKeyDAO, text: str) -> None:
            """Capture the emitting screen and key so a queued intent cannot affect a successor.

            Args:
                screen (SessionProgressScreen): Emitting instance.
                key (WorkflowSessionKeyDAO): Sidebar the question is addressed to.
                text (str): The operator's draft.
            """
            super().__init__()
            self.screen = screen
            self.key: WorkflowSessionKeyDAO = key
            self.text: str = text

    class SidebarTurnStopRequested(Message):
        """Ask the owner to stop the running sidebar turn and keep the sidebar open."""

        def __init__(self, *, screen: SessionProgressScreen, key: WorkflowSessionKeyDAO) -> None:
            """Capture the emitting screen and key.

            Args:
                screen (SessionProgressScreen): Emitting instance.
                key (WorkflowSessionKeyDAO): Sidebar whose turn stops.
            """
            super().__init__()
            self.screen = screen
            self.key: WorkflowSessionKeyDAO = key

    class SidebarEndRequested(Message):
        """Ask the owner to end the sidebar; Escape and **End sidebar** both post it."""

        def __init__(self, *, screen: SessionProgressScreen, key: WorkflowSessionKeyDAO) -> None:
            """Capture the emitting screen and key.

            Args:
                screen (SessionProgressScreen): Emitting instance.
                key (WorkflowSessionKeyDAO): Sidebar to end.
            """
            super().__init__()
            self.screen = screen
            self.key: WorkflowSessionKeyDAO = key

    class SidebarSendRequested(Message):
        """Ask the owner to send the answer of one turn to the parent; the button is spent by it."""

        def __init__(
            self,
            *,
            screen: SessionProgressScreen,
            key: WorkflowSessionKeyDAO,
            turn_id: str,
            action: Literal["send", "retry"],
        ) -> None:
            """Capture the emitting screen, key and the exact turn and action the button showed.

            Args:
                screen (SessionProgressScreen): Emitting instance.
                key (WorkflowSessionKeyDAO): Sidebar the button belongs to.
                turn_id (str): Turn the pressed button was bound to.
                action (Literal["send", "retry"]): Action the pressed button offered.
            """
            super().__init__()
            self.screen = screen
            self.key: WorkflowSessionKeyDAO = key
            self.turn_id: str = turn_id
            self.action: Literal["send", "retry"] = action

    def __init__(
        self,
        *,
        key: WorkflowSessionKeyDAO,
        viewport: ProgressViewportDAO,
        composer: Optional["AgentComposerComponent"] = None,
        sidebar_view: Optional[SidebarViewDAO] = None,
        activity_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind observation identity, saved position and an optional agent composer.

        Args:
            key (WorkflowSessionKeyDAO): Session selected from the owner list.
            viewport (ProgressViewportDAO): Saved position or initial tail intent.
            composer (Optional[AgentComposerComponent]): Composer for the
                orchestrator's own row (108.3 §5); child rows get none (108.4).
            sidebar_view (Optional[SidebarViewDAO]): Sidebar mode and subject; ``None`` keeps the
                workflow controls (Minimize, Abort child…).
            activity_clock (Callable[[], float]): Seconds clock of a sidebar's activity line.
        """
        super().__init__()
        self.key: WorkflowSessionKeyDAO = key
        self._sidebar_view: Optional[SidebarViewDAO] = sidebar_view
        # Used for the first paint that has content; later paints capture live.
        self._initial_viewport: Optional[ProgressViewportDAO] = viewport
        self._composer: Optional["AgentComposerComponent"] = composer
        self._log: Optional[ProgressLog] = ProgressLog() if sidebar_view is None else None
        self._pane: Optional[SidebarTranscriptPane] = (
            None
            if sidebar_view is None
            else SidebarTranscriptPane(
                history_reader=sidebar_view.history_reader or self._no_history, activity_clock=activity_clock
            )
        )
        self._sidebar_serial: int = 0
        self._sidebar_phase: Optional[SidebarPhase] = (
            "preparing" if sidebar_view is not None and sidebar_view.mode == "live" else None
        )
        self._state: Static = Static(markup=False, id="session-state")
        self._session_id_row: Static = Static(
            content=self._heading_text(), markup=False, id="progress-heading", classes="heading"
        )
        self._model_row: Static = Static(
            content=self._model_text(header=SessionProgressHeaderDAO()), markup=False, id="progress-model"
        )
        self._parent_session_row: Static = Static(
            content=self._parent_text(header=SessionProgressHeaderDAO()),
            markup=False,
            id="progress-parent-session-id",
        )
        self._sidebar_subject_row: Optional[Static] = (
            Static(content="Sidebar Subject", markup=False, id="sidebar-subject")
            if sidebar_view is not None
            else None
        )
        self._sidebar_editor: Optional[SidebarEditor] = (
            SidebarEditor() if sidebar_view is not None and sidebar_view.mode == "live" else None
        )
        self._subagent_task_row: Optional[Static] = (
            None
            if self.key.is_parent or sidebar_view is not None
            else Static(
                content=self._task_summary_text(header=SessionProgressHeaderDAO()),
                markup=False,
                id="subagent-task",
            )
        )
        self._task_text: Static = Static(
            content=sidebar_view.sidebar_subject if sidebar_view is not None else "",
            markup=False,
            id="task-description",
        )
        self._abort: Button = Button(label="Abort child…", id="abort-child", variant="error", disabled=True)
        self._send_button: Button = Button(
            label=SEND_LABEL, id="send-to-parent", variant="primary", disabled=True
        )
        self._send_hint: Static = Static(markup=False, id="sidebar-send-hint")
        self._send_offer: Optional[tuple[str, Literal["send", "retry"]]] = None
        self._spent_sends: set[tuple[str, str]] = set()
        self._snapshot: Optional[SessionProgressSnapshotDAO] = None
        self._last_readable: Optional[SessionProgressSnapshotDAO] = None
        self._paint_revision: int = 0
        # A restore that layout clamped (for example, before wide lines were laid
        # out), kept until it lands, the reader navigates, or it is superseded.
        self._pending_restore: Optional[ProgressViewportDAO] = None
        self._pending_navigation: int = 0
        # Navigation revision at which the reset notice appeared; None when hidden.
        self._reset_notice_navigation: Optional[int] = None
        # True from retirement until the view pops itself; it pops only while on top.
        self._close_pending: bool = False

    def compose(self) -> ComposeResult:
        """Build the native modal once when the sink pushes it."""
        with Vertical(id="progress-box", classes="-with-composer" if self._composer is not None else ""):
            with VerticalScroll(id="progress-header-scroll"):
                yield self._session_id_row
                yield self._model_row
                yield self._parent_session_row
                if self._subagent_task_row is not None:
                    yield self._subagent_task_row
                if self._sidebar_subject_row is not None:
                    yield self._sidebar_subject_row
            with VerticalScroll(id="task-scroll"):
                yield self._task_text
            yield self._state
            if self._pane is not None:
                yield self._pane
            elif self._log is not None:
                yield self._log
            if self._composer is not None:
                yield self._composer
            if self._sidebar_editor is not None:
                yield Static(
                    content=sidebar_key_hint(phase=self._sidebar_phase),
                    markup=False,
                    classes="hint",
                    id="sidebar-editor-hint",
                )
                yield self._sidebar_editor
            # Docked so overflowing content clips above the controls, never them.
            with Vertical(id="progress-footer"):
                if self._sidebar_editor is not None:
                    yield self._send_hint
                yield Static(content=self._navigation_hint(), markup=False, classes="hint")
                with Horizontal(classes="actions"):
                    yield from self._action_buttons()

    def _navigation_hint(self) -> str:
        """Return the footer hint for the current mode."""
        if self._sidebar_view is None:
            return NAVIGATION_HINT
        return SIDEBAR_LIVE_HINT if self._sidebar_view.mode == "live" else SIDEBAR_HISTORY_HINT

    def _action_buttons(self) -> ComposeResult:
        """Yield the footer buttons for the current mode: no Minimize or Abort in a sidebar."""
        if self._sidebar_view is None:
            yield Button(label="Minimize", id="minimize")
            yield self._abort
        elif self._sidebar_view.mode == "live":
            yield Button(label="End sidebar", id="end-sidebar", variant="warning")
            yield self._send_button
        else:
            yield Button(label="Close history", id="close-history")

    def on_mount(self) -> None:
        """Focus the editor (live sidebar) or the log, and watch for user navigation."""
        if self._sidebar_editor is not None:
            self._sidebar_editor.focus()
            self._render_state()
        elif self._pane is not None:
            self._pane.focus_transcript()
        if self._log is None:
            return
        if self._sidebar_editor is None:
            self._log.focus()
        self.watch(self._log, "navigation_revision", self._hide_reset_notice, init=False)
        self.watch(self._log, "virtual_size", self._retry_pending_restore, init=False)
        self.watch(self._log, "show_horizontal_scrollbar", self._retry_pending_restore, init=False)
        self.watch(self._log, "show_vertical_scrollbar", self._retry_pending_restore, init=False)

    def on_progress_log_layout_changed(self, _message: ProgressLog.LayoutChanged) -> None:
        """Retry a clamped restore once the log has been laid out again.

        Args:
            _message (ProgressLog.LayoutChanged): Resize notification from the log.
        """
        self._retry_pending_restore()

    def apply_snapshot(self, *, snapshot: SessionProgressSnapshotDAO) -> None:
        """Paint safe status and changed content after coordinator freshness checks.

        WHAT: Always refreshes the header, task text, status line and Abort eligibility,
            even when the transcript revision is unchanged and without touching the log; paints
            content only for readable (available/empty) snapshots, so stale or
            unavailable results keep the last good content and position.
        WHO: The app's progress sink, for the screen object it still owns.
        WHEN: On every validated progress delivery while the screen is mounted.

        Args:
            snapshot (SessionProgressSnapshotDAO): Bounded public progress result.
        """
        if self._is_older_sidebar_state(snapshot=snapshot):
            return
        if snapshot.sidebar_phase is not None:
            self._show_sidebar_state(
                phase=snapshot.sidebar_phase, waiting_messages=snapshot.sidebar_waiting_messages
            )
        self._paint_header(header=snapshot.header)
        self._task_text.update(content=snapshot.task_text)
        self._abort.disabled = snapshot.abort_target is None
        self._snapshot = snapshot
        self._paint_send(snapshot=snapshot)
        if snapshot.availability in _READABLE_AVAILABILITY and self._pane is not None:
            self._last_readable = snapshot
        elif snapshot.availability in _READABLE_AVAILABILITY:
            self._apply_content(snapshot=snapshot)
        self._render_state()

    def _is_older_sidebar_state(self, *, snapshot: SessionProgressSnapshotDAO) -> bool:
        """Return whether ``snapshot`` shows a live sidebar state older than one already painted.

        A late read can finish after the owner told this view a newer status directly; the
        serial lets the view keep the newer one.
        """
        if snapshot.sidebar_serial == 0:
            return False
        if snapshot.sidebar_serial < self._sidebar_serial:
            return True
        self._sidebar_serial = snapshot.sidebar_serial
        return False

    @property
    def sidebar_phase(self) -> Optional[SidebarPhase]:
        """Return the live sidebar phase the keys act on; ``None`` for any other view."""
        return self._sidebar_phase

    @property
    def is_live_sidebar(self) -> bool:
        """Return whether this view is the modal of a live (not reread) sidebar."""
        return self._sidebar_editor is not None

    def apply_sidebar_state(self, *, phase: SidebarPhase, waiting_messages: int, serial: int) -> None:
        """Take the owner's newest phase at once; a state older than one already shown is ignored.

        Args:
            phase (SidebarPhase): The sidebar's phase now.
            waiting_messages (int): Typed messages the agent has not taken yet.
            serial (int): Order of this change among the owner's status changes.
        """
        if serial < self._sidebar_serial:
            return
        self._sidebar_serial = serial
        self._show_sidebar_state(phase=phase, waiting_messages=waiting_messages)

    def _show_sidebar_state(self, *, phase: SidebarPhase, waiting_messages: int) -> None:
        """Remember the phase, repaint the key hint and tell the activity line what still waits."""
        self._sidebar_phase = phase
        if self._pane is not None:
            self._pane.show_waiting_messages(count=waiting_messages)
        if self.is_mounted:
            self.query_one("#sidebar-editor-hint", Static).update(content=sidebar_key_hint(phase=phase))

    def restore_draft(self, *, text: str) -> None:
        """Put text the stopped turn never took back in the editor, above the current draft.

        Args:
            text (str): The messages to return, already joined.
        """
        editor: Optional[SidebarEditor] = self._sidebar_editor
        if editor is None:
            return
        draft: str = editor.text
        editor.load_text(f"{text}\n\n{draft}" if draft else text)
        editor.move_cursor(editor.document.end)

    def request_interrupt(self) -> None:
        """Handle Ctrl+C: stop the running turn, or say that Escape ends an idle sidebar."""
        if self._sidebar_phase == "stopping":
            return
        if self._sidebar_phase == "answering":
            self.post_message(self.SidebarTurnStopRequested(screen=self, key=self.key))
            return
        self.notify(message=SIDEBAR_IDLE_INTERRUPT_HINT, markup=False)

    @staticmethod
    async def _no_history() -> list[TranscriptEntryDAO]:
        """Return no stored entries for a view opened without a reader."""
        return []

    def _paint_send(self, *, snapshot: SessionProgressSnapshotDAO) -> None:
        """Bind the send control to the snapshot's one turn and action; a pressed one stays spent."""
        self._send_hint.update(content=snapshot.sidebar_send_hint or "")
        self._send_hint.display = snapshot.sidebar_send_hint is not None
        action, turn_id = snapshot.sidebar_send_action, snapshot.sidebar_send_turn_id
        if action == "none" or turn_id is None:
            self._send_offer = None
            self._spent_sends.clear()
            self._send_button.label = SEND_LABEL
            self._send_button.disabled = True
            return
        self._send_offer = (turn_id, action)
        self._send_button.label = RETRY_SEND_LABEL if action == "retry" else SEND_LABEL
        self._send_button.disabled = (turn_id, action) in self._spent_sends

    @on(Button.Pressed, "#send-to-parent")
    def _send_pressed(self) -> None:
        """Spend the button, then ask the app to approve exactly the turn and action it showed."""
        offer: Optional[tuple[str, Literal["send", "retry"]]] = self._send_offer
        if offer is None or offer in self._spent_sends:
            return
        self._spent_sends.add(offer)
        self._send_button.disabled = True
        self.post_message(
            self.SidebarSendRequested(screen=self, key=self.key, turn_id=offer[0], action=offer[1])
        )

    def _heading_text(self) -> str:
        """Return the Session ID row."""
        return f"Session ID · {self.key.session_id}"

    @staticmethod
    def _model_text(*, header: SessionProgressHeaderDAO) -> str:
        """Return the Model row, with the placeholder for an unknown model."""
        return f"Model · {header.model_name or _UNKNOWN_MODEL}"

    @staticmethod
    def _parent_text(*, header: SessionProgressHeaderDAO) -> str:
        """Return the Parent Session ID row, with the placeholder for an unknown parent."""
        return f"Parent Session ID · {header.parent_session_id or _UNKNOWN_VALUE}"

    @staticmethod
    def _task_summary_text(*, header: SessionProgressHeaderDAO) -> str:
        """Return the Subagent Task row."""
        return f"Subagent Task · {header.task_summary or _UNKNOWN_VALUE}"

    def _paint_header(self, *, header: SessionProgressHeaderDAO) -> None:
        """Repaint the header rows from the delivered header; the log and viewport are untouched.

        Args:
            header (SessionProgressHeaderDAO): Verified header of the accepted delivery.
        """
        self._model_row.update(content=self._model_text(header=header))
        self._parent_session_row.update(content=self._parent_text(header=header))
        if self._subagent_task_row is not None:
            self._subagent_task_row.update(content=self._task_summary_text(header=header))

    @property
    def _workflow_log(self) -> ProgressLog:
        """Return the workflow log; only workflow views paint through it."""
        if self._log is None:
            raise RuntimeError("A sidebar view paints through its transcript pane, not a log.")
        return self._log

    @property
    def is_live(self) -> bool:
        """Return whether the screen is mounted and still attached to the app.

        Textual 8 keeps ``is_mounted`` True after a dismissed screen is removed,
        so delayed callbacks also require ``is_attached``.
        """
        return self.is_mounted and self.is_attached

    def capture_viewport(self) -> ProgressViewportDAO:
        """Return reader state to the sink on refresh/minimize.

        Returns:
            ProgressViewportDAO: Current offsets independent of execution.
        """
        if self._log is None:
            return ProgressViewportDAO()
        return ProgressViewportDAO.capture(log=self._log)

    def retire(self) -> None:
        """Close this view now when it is active, otherwise as soon as it is active again.

        WHAT: Textual's ``dismiss`` pops whatever screen is on top, so a view
            covered by an unrelated modal never dismisses itself under it; it
            waits for that modal to close and then leaves the stack on resume.
        WHO: The app's progress sink when it minimizes, replaces or disposes it.
        WHEN: After the sink stopped owning the view; repeated calls close it once.
        """
        self._close_pending = True
        self._close_if_on_top()

    def on_screen_resume(self) -> None:
        """Finish a retirement deferred while an unrelated modal covered this view."""
        self._close_if_on_top()

    def _close_if_on_top(self) -> None:
        """Pop this view once, and only while it is the active screen.

        WHAT: ``ScreenResume`` is queued, so it can reach this view after it
            already left the stack or after another screen was pushed above
            it; ``dismiss`` would then pop that other screen or an empty stack.
        WHO: ``retire`` and ``on_screen_resume``.
        WHEN: Whenever a pending close may now be possible.
        """
        if not (self._close_pending and self.is_active):
            return
        self._close_pending = False
        self.dismiss()

    def action_minimize(self) -> None:
        """Ask the app to minimize; in a live sidebar, to stop the running turn or to end it.

        A second press while the turn is stopping does nothing, so a quick double press cannot end
        the sidebar by accident. A workflow session is never cancelled.
        """
        if self._sidebar_view is not None and self._sidebar_view.mode == "live":
            self._escape_in_live_sidebar()
            return
        self.post_message(self.Minimized(screen=self))

    def _escape_in_live_sidebar(self) -> None:
        """Stop the turn while one runs, ignore Escape while it stops, end the sidebar otherwise."""
        if self._sidebar_phase == "stopping":
            return
        if self._sidebar_phase == "answering":
            self.post_message(self.SidebarTurnStopRequested(screen=self, key=self.key))
            return
        self.post_message(self.SidebarEndRequested(screen=self, key=self.key))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> Optional[bool]:
        """Offer the transcript keys only to a sidebar view; workflow views leave them to the app."""
        if action in self._SIDEBAR_ACTIONS:
            return self._pane is not None
        return True

    def action_toggle_full_screen(self) -> None:
        """Grow this view to the whole terminal, or return it to its normal size.

        The sidebar transcript reflows by itself. The workflow log wraps text when it is
        written, so it is written again once the new width is laid out.
        """
        viewport: Optional[ProgressViewportDAO] = (
            self._delivery_viewport() if self._log is not None and self._last_readable is not None else None
        )
        self.toggle_class("-full-screen")
        if viewport is not None:
            self.call_after_refresh(self._rewrap_log, viewport=viewport)

    def _rewrap_log(self, *, viewport: ProgressViewportDAO) -> None:
        """Write the painted entries again at the log's current width.

        Args:
            viewport (ProgressViewportDAO): Reader's position before the size changed.
        """
        if not self.is_live or self._last_readable is None:
            return
        self._workflow_log.clear()
        for entry in self._last_readable.entries:
            WorkflowTranscriptRenderer.write_entry(log=self._workflow_log, entry=entry)
        self._schedule_restore(viewport=viewport)

    def action_toggle_details(self) -> None:
        """Expand or collapse every transcript block without waiting for the pane."""
        if self._pane is not None:
            self.run_worker(self._pane.toggle_details(), group="sidebar-details", exit_on_error=False)

    def action_copy_visible_text(self) -> None:
        """Copy the focused block, the editor's selection, or this sidebar's transcript.

        The app's own action falls back to the parent's prompt and conversation, so only its
        clipboard is reused here.
        """
        if self._pane is None:
            return
        block_text: Optional[Callable[[], str]] = getattr(self.focused, "get_copyable_text", None)
        selected: str = self._sidebar_editor.selected_text if self._sidebar_editor is not None else ""
        text: str = (block_text() if block_text is not None else "") or selected or self._pane.copy_text()
        if text:
            self.app.copy_to_clipboard(text)

    def action_copy_raw_markdown(self) -> None:
        """Use the app's raw Markdown copy action."""
        self.run_worker(self.app.action_copy_raw_markdown(), group="sidebar-copy", exit_on_error=False)  # type: ignore[attr-defined]

    async def begin_sidebar_turn(self, *, text: str) -> None:
        """Show the operator's text and the activity line of a new turn.

        Args:
            text (str): The question or subject the operator sees.
        """
        if self._pane is not None:
            await self._pane.begin_turn(text=text)

    async def present_sidebar_event(self, *, event: AgentStreamEventDAO) -> None:
        """Paint one live event of the running sidebar turn.

        Args:
            event (AgentStreamEventDAO): The next event of the turn.
        """
        if self._pane is not None:
            await self._pane.present_event(event=event)

    async def present_sidebar_note(self, *, text: str) -> None:
        """Write one workflow note line into the sidebar's transcript.

        Args:
            text (str): The finished note line.
        """
        if self._pane is not None:
            await self._pane.present_note(text=text)

    async def end_sidebar_turn(self, *, outcome: TurnOutcomeDAO, failure_already_shown: bool) -> None:
        """End the turn's activity line and show its failure reason when no event did.

        Args:
            outcome (TurnOutcomeDAO): How the turn ended.
            failure_already_shown (bool): True when a failure event already painted the reason.
        """
        if self._pane is not None:
            await self._pane.end_turn(outcome=outcome, failure_already_shown=failure_already_shown)

    def clear_sidebar_editor(self) -> None:
        """Empty the local editor after the owner accepted its question."""
        if self._sidebar_editor is not None:
            self._sidebar_editor.load_text("")

    @on(SidebarEditor.Submitted)
    def _sidebar_question_submitted(self, event: SidebarEditor.Submitted) -> None:
        """Forward the draft to the app; the editor is cleared only once the owner accepts it."""
        event.stop()
        self.post_message(self.SidebarPromptSubmitted(screen=self, key=self.key, text=event.text))

    @on(Button.Pressed, "#end-sidebar")
    def _end_sidebar_pressed(self) -> None:
        """**End sidebar** always ends the sidebar, whatever turn is running."""
        self.post_message(self.SidebarEndRequested(screen=self, key=self.key))

    @on(Button.Pressed, "#close-history")
    def _close_history_pressed(self) -> None:
        """Close the read-only reread without touching any session."""
        self.post_message(self.Minimized(screen=self))

    @on(Button.Pressed, "#minimize")
    def _minimize_pressed(self) -> None:
        """Map mouse activation to the Escape semantic message."""
        self.action_minimize()

    @on(Button.Pressed, "#abort-child")
    def _abort_pressed(self) -> None:
        """Emit the currently displayed eligible identity for confirmation."""
        target: Optional[ChildAbortTargetDAO] = self._snapshot.abort_target if self._snapshot else None
        if target is not None:
            self.post_message(self.AbortRequested(target=target, screen=self))

    def _apply_content(self, *, snapshot: SessionProgressSnapshotDAO) -> None:
        """Append or rebuild only when the loader revision changes at delivery.

        Args:
            snapshot (SessionProgressSnapshotDAO): Readable current observation.
        """
        previous: Optional[SessionProgressSnapshotDAO] = self._last_readable
        self._last_readable = snapshot
        if previous is not None and previous.revision == snapshot.revision:
            return
        viewport: ProgressViewportDAO = self._delivery_viewport()
        self._paint_entries(previous=previous, snapshot=snapshot)
        self._schedule_restore(viewport=viewport)

    def _delivery_viewport(self) -> ProgressViewportDAO:
        """Choose the position to restore: saved intent until content first lands, else live.

        Returns:
            ProgressViewportDAO: Saved viewport while the log is still empty, else the
                reader's position captured right now.
        """
        if self._initial_viewport is not None and not self._workflow_log.lines:
            return self._initial_viewport
        if (
            self._pending_restore is not None
            and self._pending_navigation == self._workflow_log.navigation_revision
        ):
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
            self._workflow_log.clear()
            self._show_reset_notice(previous=previous, snapshot=snapshot)
            kept = 0
        for entry in snapshot.entries[kept:]:
            WorkflowTranscriptRenderer.write_entry(log=self._workflow_log, entry=entry)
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
        self._reset_notice_navigation = self._workflow_log.navigation_revision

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
        self._render_state()

    def _render_state(self) -> None:
        """Paint the status line: notices, a coloured status badge, then its observation time."""
        notices: list[str] = []
        if self._reset_notice_navigation is not None:
            notices.append(PROGRESS_RESET_VIEW_NOTICE)
        if self._snapshot is not None and self._snapshot.notice:
            notices.append(self._snapshot.notice)
        status_parts: list[str] = self._status_parts()
        fields: list[Text] = [Text(notice) for notice in notices]
        if self._last_readable is not None:
            fields.append(self._status_badge(status=status_parts.pop(0)))
        fields.extend(Text(part) for part in status_parts)
        self._state.update(content=Text(" · ").join(fields))

    def _status_badge(self, *, status: str) -> Text:
        """Return the status word with its glyph, coloured by the active theme.

        Args:
            status (str): Readable status from the observed snapshot.

        Returns:
            Text: Glyph and bold status word in the matching theme colour.
        """
        variables: dict[str, str] = self.app.get_css_variables()
        glyph, token = _STATUS_FALLBACK
        lowered: str = status.strip().lower()
        for name, badge in _STATUS_BADGES.items():
            if name in lowered:
                glyph, token = badge
                break
        colour: str = variables[token]
        return Text.assemble((f"{glyph} ", colour), (status, f"bold {colour}"))

    def _status_parts(self) -> list[str]:
        """Return the last readable status and update time, or a waiting placeholder.

        Returns:
            list[str]: Status, refresh cadence and update time; a single loading
                notice before any readable snapshot.
        """
        readable: Optional[SessionProgressSnapshotDAO] = self._last_readable
        if readable is None:
            return [SIDEBAR_PREPARING_NOTICE if self._sidebar_editor is not None else "Loading progress…"]
        updated: str = datetime.fromisoformat(readable.observed_at).strftime("%H:%M:%S")
        return [readable.status, "Refresh every 5s", f"Updated {updated}"]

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
            navigation=self._workflow_log.navigation_revision,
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
        if navigation != self._workflow_log.navigation_revision:
            return
        if not viewport.restore(log=self._workflow_log):
            self._pending_restore = viewport
            self._pending_navigation = navigation

    def _retry_pending_restore(self) -> None:
        """Land a pending restore after layout changed, unless the reader navigated."""
        viewport: Optional[ProgressViewportDAO] = self._pending_restore
        if viewport is None or not self.is_live:
            return
        if self._pending_navigation != self._workflow_log.navigation_revision:
            self._pending_restore = None
            return
        if viewport.restore(log=self._workflow_log):
            self._pending_restore = None
