"""Navigable workflow session list below the Slo prompt (feature 94 a.2).

``SubAgentFleetPanel`` keeps its historical location and class identity: SloTUI
mounts exactly one below ``PromptInputComponent`` and above ``UsageStatusBar``. It is a
presentation-only consumer of ``WorkflowSessionSnapshotDAO``: a heading and one
stable native ``ListView`` of ``SubAgentFleetRow`` items keyed by the composite
``(orchestrator_session_id, session_id)``. It never reads files, owns execution
status or runs a timer; the application supplies snapshots and receives the
``SessionSelected`` key on Enter or click, which opens the view where the user
messages that agent. ``SessionHighlighted`` announces each new highlighted agent;
the visualizer previews it and SloTUI ignores it. On a summary line (spec 123)
Right and Left post ``SubAgentsToggled`` and Ctrl+G posts ``VisualizerRequested``.

While the topmost visible row is a sub-agent whose running orchestrator row is
scrolled out above it, a ``PinnedOrchestratorLine`` between heading and list
repeats that orchestrator row; a click on it selects the orchestrator like its
row does. An ended orchestrator is never pinned.

Layout (heading plus at most five rows, 25% of the screen, one row on short
screens, a cap that grows to 30% of the screen while a line is pinned, a resize
notice below 60x20) lives in ``src/tui/components/workflow_progress/css.tcss``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import ClassVar, Literal, Optional

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import ListItem, ListView, Static

from src.tui.widgets.sub_agent_fleet_row import PinnedOrchestratorLine, SessionLabel, SubAgentFleetRow
from src.tui.workflows.dao import (
    ENDED_ORCHESTRATOR_STATUSES,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
    WorkflowSessionSnapshotDAO,
)

__all__ = ["FleetSessionList", "SubAgentFleetPanel"]

_LOGGER = logging.getLogger(__name__)

SESSION_LIST_HEADING: str = "Ongoing workflow tasks"
"""Fixed heading painted above the rows."""

SUMMARY_HEADING: str = f"{SESSION_LIST_HEADING} · Enter message · ←→ sub-agents · Ctrl+G visualizer"
"""Heading while a summary line is listed; it names the keys and fits 80 columns."""

RESIZE_NOTICE: str = "Enlarge the terminal to 60x20 to browse workflow tasks"
"""Compact notice shown instead of the rows below the minimum interactive size."""


class FleetSessionList(ListView):
    """Expose user navigation generation without changing native list actions.

    Private to ``SubAgentFleetPanel``. Every local key, click and wheel event
    advances ``navigation_revision`` synchronously before native delegation, so a
    restoration queued by a structural refresh can tell that the user moved since.
    """

    # Not letters or Space: the app sends printable keys to the prompt.
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(key="right", action="toggle_sub_agents(True)", description="show sub-agents", show=False),
        Binding(key="left", action="toggle_sub_agents(False)", description="hide sub-agents", show=False),
        Binding(key="ctrl+g", action="open_visualizer", description="visualizer", show=False),
    ]

    class KeyRequested(Message):
        """Tell the panel which list key was pressed on the highlighted row."""

        def __init__(self, *, action: Literal["show", "hide", "visualize"]) -> None:
            """Capture the requested action.

            Args:
                action (Literal["show", "hide", "visualize"]): What the key asks for.
            """
            super().__init__()
            self.action: Literal["show", "hide", "visualize"] = action

    def __init__(self) -> None:
        """Initialize the generation before the panel mounts the list."""
        super().__init__()
        self.navigation_revision: int = 0

    async def _on_key(self, event: events.Key) -> None:
        """Invalidate queued restoration before native keyboard navigation.

        Args:
            event (events.Key): Local key event from Textual.
        """
        self.navigation_revision += 1
        await super()._on_key(event)

    def action_toggle_sub_agents(self, shown: bool) -> None:
        """Ask to show or hide the highlighted workflow's sub-agents.

        Args:
            shown (bool): True for Right, False for Left.
        """
        self.post_message(self.KeyRequested(action="show" if shown else "hide"))

    def action_open_visualizer(self) -> None:
        """Ask for the highlighted workflow's visualizer."""
        self.post_message(self.KeyRequested(action="visualize"))

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        """Invalidate restoration before native click selection.

        Args:
            event (events.MouseDown): Local mouse event.
        """
        self.navigation_revision += 1
        await super()._on_mouse_down(event)

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        """Let native upward scrolling supersede a queued restoration.

        Args:
            event (events.MouseScrollUp): Native wheel event.
        """
        self.navigation_revision += 1
        super()._on_mouse_scroll_up(event)

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        """Let native downward scrolling supersede a queued restoration.

        Args:
            event (events.MouseScrollDown): Native wheel event.
        """
        self.navigation_revision += 1
        super()._on_mouse_scroll_down(event)


class SubAgentFleetPanel(Vertical):
    """Display owner-scoped rows and emit selection; never read execution files.

    Invariants: the ``FleetSessionList`` stays mounted for the panel's lifetime;
    ``_rows`` mirrors the mounted items in display order with unique keys, even
    after a failed mount; at most one row application runs at a time, and a
    cancelled caller never interrupts it (shielded). A failure reaches only the
    caller that started it, so a later ``apply_snapshot`` or ``reset`` still runs
    and ``reset`` ends with the panel empty.
    """

    class SessionSelected(Message):
        """Request inspection of one exact composite key."""

        def __init__(self, *, key: WorkflowSessionKeyDAO) -> None:
            """Capture the row identity on native activation.

            Args:
                key (WorkflowSessionKeyDAO): Unclipped identity to inspect.
            """
            super().__init__()
            self.key: WorkflowSessionKeyDAO = key

    class SessionHighlighted(Message):
        """The highlighted agent changed.

        Posted once per change of the key: a refresh or rebuild that keeps the same
        agent highlighted posts nothing.
        """

        def __init__(self, *, key: WorkflowSessionKeyDAO) -> None:
            """Capture the identity of the row highlighted now.

            Args:
                key (WorkflowSessionKeyDAO): Unclipped identity of the highlighted agent.
            """
            super().__init__()
            self.key: WorkflowSessionKeyDAO = key

    class SubAgentsToggled(Message):
        """Request one summarized workflow's sub-agent rows to be shown or hidden."""

        def __init__(self, *, key: WorkflowSessionKeyDAO, shown: bool) -> None:
            """Capture the workflow and the wanted state.

            Args:
                key (WorkflowSessionKeyDAO): Key of the workflow's summary line.
                shown (bool): Whether its sub-agent rows are listed.
            """
            super().__init__()
            self.key: WorkflowSessionKeyDAO = key
            self.shown: bool = shown

    class VisualizerRequested(Message):
        """Request the visualizer for one current workflow shown as a summary line."""

        def __init__(self, *, parent_session_id: str) -> None:
            """Capture the workflow's orchestrator on native activation.

            Args:
                parent_session_id (str): Orchestrator session to visualize.
            """
            super().__init__()
            self.parent_session_id: str = parent_session_id

    def __init__(self, *, session_label: SessionLabel = "full") -> None:
        """Create presentation state when an app composes its single panel.

        Args:
            session_label (SessionLabel, optional): How rows name their session.
                Defaults to ``"full"``.
        """
        super().__init__()
        self._session_label: SessionLabel = session_label
        self._heading: Static = Static(
            content=SESSION_LIST_HEADING,
            markup=False,
            classes="workflow-sessions-heading",
        )
        self._resize_notice: Static = Static(
            content=RESIZE_NOTICE,
            markup=False,
            classes="workflow-sessions-resize-notice",
        )
        self._pinned_orchestrator_line: PinnedOrchestratorLine = PinnedOrchestratorLine(
            session_label=session_label
        )
        self._list: FleetSessionList = FleetSessionList()
        self._rows: list[SubAgentFleetRow] = []
        self._has_summary_line: bool = False
        # True from a rebuild of the rows until their scroll offset is back: the
        # offsets in between are not where the user scrolled to.
        self._is_restoring_position: bool = False
        self._apply_lock: asyncio.Lock = asyncio.Lock()
        self._apply_task: Optional[asyncio.Task[None]] = None
        # Latest highlighted row, kept so user navigation during a structural
        # mount can be clamped onto the new rows, and so only a changed key is
        # announced. None once the panel is empty.
        self._navigation_key: Optional[WorkflowSessionKeyDAO] = None
        self._navigation_index: int = 0
        self.display = False

    def compose(self) -> ComposeResult:
        """Yield the heading, the resize notice, the pinned line and the native focusable list."""
        yield self._heading
        yield self._resize_notice
        yield self._pinned_orchestrator_line
        yield self._list

    def on_mount(self) -> None:
        """Follow the list's scroll position to know which row is topmost."""
        self.watch(
            obj=self._list, attribute_name="scroll_y", callback=self._update_pinned_orchestrator, init=False
        )

    async def apply_snapshot(self, *, snapshot: WorkflowSessionSnapshotDAO) -> None:
        """Apply one service result without stealing editor or modal focus.

        WHAT: Updates labels in place when the key order is unchanged and mounts only
            the added rows when new ones follow it; otherwise rebuilds the items and
            restores the selection by key. Hides the panel when the snapshot is
            empty. Never focuses anything.
        WHO: SloTUI whenever it holds a fresh session snapshot.
        WHEN: Serialized under the panel lock; an unfinished application left by
            a cancelled caller is joined first without inheriting its outcome.

        Args:
            snapshot (WorkflowSessionSnapshotDAO): Ordered authoritative view rows.
        """
        async with self._apply_lock:
            await self._join_unfinished_application()
            self._apply_task = asyncio.create_task(
                self._apply_rows(rows=self._unique_rows(snapshot=snapshot))
            )
            self._apply_task.add_done_callback(self._log_application_failure)
            await asyncio.shield(self._apply_task)

    async def _join_unfinished_application(self) -> None:
        """Wait for an application whose cancelled caller released the lock early.

        ``asyncio.wait`` neither cancels nor re-raises: a failure belongs to the
        caller that started that application, or to the failure log when that
        caller was cancelled, so a later caller never inherits a stale error.
        """
        if self._apply_task is not None and not self._apply_task.done():
            await asyncio.wait({self._apply_task})

    @staticmethod
    def _log_application_failure(task: asyncio.Task[None]) -> None:
        """Record a failed application, including one whose caller was cancelled.

        A cancelled shielded caller detaches from its task, so without this
        observer an orphaned failure would surface only as asyncio's "Task
        exception was never retrieved". The starting caller, when still
        waiting, also receives the exception through its own shielded await.

        Args:
            task (asyncio.Task[None]): Finished row application.
        """
        if task.cancelled() or task.exception() is None:
            return
        _LOGGER.warning("workflow_session_list_apply_failed", exc_info=task.exception())

    async def reset(self) -> None:
        """Discard presentation on owner replacement.

        WHO: SloTUI's workflow observation teardown (``/new`` adoption and
            unmount), never prompt completion.
        WHEN: After the old owner's coordinator, service and sink are closed; it
            joins any in-flight application through the lock.
        """
        await self.apply_snapshot(snapshot=WorkflowSessionSnapshotDAO())

    def focus_sessions(self) -> None:
        """Focus available rows only when the app explicitly requests navigation."""
        if self._rows:
            self._list.focus()

    @staticmethod
    def _unique_rows(*, snapshot: WorkflowSessionSnapshotDAO) -> tuple[WorkflowSessionRowDAO, ...]:
        """Keep the first row per key as a defense against a duplicating service.

        Args:
            snapshot (WorkflowSessionSnapshotDAO): Service result.

        Returns:
            tuple[WorkflowSessionRowDAO, ...]: Rows in order with unique keys.
        """
        rows_by_key: dict[WorkflowSessionKeyDAO, WorkflowSessionRowDAO] = {}
        for row in snapshot.rows:
            rows_by_key.setdefault(row.key, row)
        return tuple(rows_by_key.values())

    async def _apply_rows(self, *, rows: tuple[WorkflowSessionRowDAO, ...]) -> None:
        """Keep the widgets of listed rows that stay in place; called under the application lock.

        Args:
            rows (tuple[WorkflowSessionRowDAO, ...]): New unique rows in order.
        """
        has_summary_line: bool = any(row.sub_agent_counts is not None for row in rows)
        if has_summary_line != self._has_summary_line:
            self._has_summary_line = has_summary_line
            self._heading.update(content=SUMMARY_HEADING if has_summary_line else SESSION_LIST_HEADING)
        if not self._starts_with_listed_rows(rows=rows):
            await self._replace_rows(rows=rows)
            return
        listed_count: int = len(self._rows)
        for item, row in zip(self._rows, rows):
            item.apply_row(row=row)
        if len(rows) > listed_count:
            await self._append_rows(rows=rows[listed_count:])
        self._update_pinned_orchestrator()

    def _starts_with_listed_rows(self, *, rows: tuple[WorkflowSessionRowDAO, ...]) -> bool:
        """Return whether every listed row keeps its place, so nothing has to be rebuilt.

        Args:
            rows (tuple[WorkflowSessionRowDAO, ...]): New unique rows in order.

        Returns:
            bool: True for the same keys, or the same keys followed by added ones. The
                first paint has no listed rows to keep and is a rebuild.
        """
        if not self._rows:
            return not rows
        listed_keys: list[WorkflowSessionKeyDAO] = [item.row.key for item in self._rows]
        return [row.key for row in rows[: len(listed_keys)]] == listed_keys

    async def _append_rows(self, *, rows: tuple[WorkflowSessionRowDAO, ...]) -> None:
        """Mount added rows after the listed ones; highlight and scroll stay as they are.

        Args:
            rows (tuple[WorkflowSessionRowDAO, ...]): Added unique rows, at least one.
        """
        added: list[SubAgentFleetRow] = self._build_row_widgets(rows=rows)
        # Known before they mount, so a highlight that reaches one meanwhile counts.
        self._rows = [*self._rows, *added]
        try:
            await self._list.extend(added)
        finally:
            self._adopt_mounted_rows()
        if self._list.index is None:  # An earlier failed rebuild left the rows without a highlight.
            self._list.index = 0

    async def _replace_rows(self, *, rows: tuple[WorkflowSessionRowDAO, ...]) -> None:
        """Rebuild the items and restore selection after a structural change.

        Args:
            rows (tuple[WorkflowSessionRowDAO, ...]): New unique rows, possibly empty.
        """
        old_index: int = min(self._list.index or 0, max(0, len(self._rows) - 1))
        old_key: Optional[WorkflowSessionKeyDAO] = self._rows[old_index].row.key if self._rows else None
        old_y: float = self._list.scroll_y
        revision: int = self._list.navigation_revision
        self._is_restoring_position = True
        try:
            await self._list.clear()
            self._rows = self._build_row_widgets(rows=rows)
            # An empty extend still calls Textual's mount, which refuses once
            # the app is exiting (``is_attached`` is False); zero rows need no mount.
            if self._rows:
                await self._list.extend(self._rows)
        except BaseException:
            self._is_restoring_position = False  # No restoration follows a failed rebuild.
            raise
        finally:
            self._adopt_mounted_rows()
        self._list.index = self._restored_index(revision=revision, key=old_key, index=old_index)
        self._list.call_after_refresh(self._queue_position_restore, revision=revision, y=old_y)

    def _build_row_widgets(self, *, rows: tuple[WorkflowSessionRowDAO, ...]) -> list[SubAgentFleetRow]:
        """Return an unmounted widget per row, in order, with this panel's session label.

        Args:
            rows (tuple[WorkflowSessionRowDAO, ...]): Rows to list.

        Returns:
            list[SubAgentFleetRow]: Widgets to mount.
        """
        return [SubAgentFleetRow(row=row, session_label=self._session_label) for row in rows]

    def _adopt_mounted_rows(self) -> None:
        """Mirror the rows actually mounted, so a failed mount cannot leave drift.

        A partial ``clear``/``extend`` failure leaves an unknown subset mounted;
        the next application then compares keys against what is on screen and
        mounts what is missing instead of updating rows that never mounted. An
        empty panel forgets its highlight, so the next owner's first row is announced.
        """
        self._rows = [item for item in self._list.children if isinstance(item, SubAgentFleetRow)]
        self.display = bool(self._rows)
        if not self._rows:
            self._navigation_key = None

    def _restored_index(
        self,
        *,
        revision: int,
        key: Optional[WorkflowSessionKeyDAO],
        index: int,
    ) -> Optional[int]:
        """Choose the highlighted index for the rebuilt rows.

        Args:
            revision (int): Navigation revision captured before the rebuild.
            key (Optional[WorkflowSessionKeyDAO]): Key highlighted before the rebuild.
            index (int): Index highlighted before the rebuild.

        Returns:
            Optional[int]: The old key's new index, else the clamped old index.
                When the user navigated during the rebuild, the latest highlighted
                key (or its clamped index) wins instead. None when empty.
        """
        if not self._rows:
            return None
        if revision != self._list.navigation_revision:
            return self._index_of(key=self._navigation_key, fallback=self._navigation_index)
        return self._index_of(key=key, fallback=index)

    def _index_of(self, *, key: Optional[WorkflowSessionKeyDAO], fallback: int) -> int:
        """Locate a key among the current rows, or clamp a fallback index.

        Args:
            key (Optional[WorkflowSessionKeyDAO]): Key to find.
            fallback (int): Index used when the key is gone.

        Returns:
            int: A valid index into the current (nonempty) rows.
        """
        keys: list[WorkflowSessionKeyDAO] = [item.row.key for item in self._rows]
        if key in keys:
            return keys.index(key)
        return min(fallback, len(keys) - 1)

    def _queue_position_restore(self, *, revision: int, y: float) -> None:
        """Queue offset restoration behind the native highlight scroll.

        Setting the index made the native ``watch_index`` queue
        ``scroll_to_widget`` on the list's refresh queue ahead of this callback;
        that scroll defers its own ``_scroll_to`` by one more hop on the same
        queue. Restoring one hop later lets the saved offset win, so a
        wheel-scrolled list does not jump back to the highlighted row.

        Args:
            revision (int): Navigation revision captured before mounting rows.
            y (float): Previous list scroll offset.
        """
        self._list.call_after_refresh(self._restore_position, revision=revision, y=y)

    def _restore_position(self, *, revision: int, y: float) -> None:
        """Restore the scroll offset after layout unless navigation superseded it.

        The previous offset is clamped to the new range; the highlighted row
        is not scrolled into view, so a wheel-scrolled list stays where it was.
        The pinned orchestrator follows the final offset either way.

        Args:
            revision (int): Navigation revision captured before mounting rows.
            y (float): Previous list scroll offset.
        """
        self._is_restoring_position = False
        if not self.is_mounted:
            return
        if revision == self._list.navigation_revision:
            self._list.scroll_to(y=min(y, self._list.max_scroll_y), animate=False, immediate=True)
        self._update_pinned_orchestrator()

    def _update_pinned_orchestrator(self) -> None:
        """Pin the running orchestrator of the topmost visible sub-agent, or unpin when it needs none.

        Runs after every scroll step and row application; it costs a repaint only
        when the pinned text changed and a layout only when the line comes or goes.
        Skipped while a rebuild moves the offset; ``_restore_position`` catches up.
        """
        if self._is_restoring_position:
            return
        orchestrator: Optional[SubAgentFleetRow] = self._orchestrator_scrolled_out_of_view()
        if orchestrator is not None:
            self._pinned_orchestrator_line.show_orchestrator(row=orchestrator.row)
        self.set_class(orchestrator is not None, "-orchestrator-pinned")

    def _orchestrator_scrolled_out_of_view(self) -> Optional[SubAgentFleetRow]:
        """Return the running orchestrator row above the viewport that owns the topmost visible sub-agent.

        Returns:
            Optional[SubAgentFleetRow]: None when the topmost row is no sub-agent, its
                orchestrator has no row above it, or that orchestrator has ended.
        """
        topmost_index: int = self._list.scroll_offset.y  # Every row is one line high.
        if topmost_index >= len(self._rows) or self._rows[topmost_index].row.role != "child":
            return None
        orchestrator: Optional[SubAgentFleetRow] = self._orchestrator_row_of(
            row=self._rows[topmost_index].row, listed_rows=self._rows[:topmost_index]
        )
        if orchestrator is None or orchestrator.row.status in ENDED_ORCHESTRATOR_STATUSES:
            return None
        return orchestrator

    @on(ListView.Highlighted)
    def _remember_selection(self, event: ListView.Highlighted) -> None:
        """Retain the latest valid selection and announce it when the agent changed.

        Args:
            event (ListView.Highlighted): Native or programmatic highlight update.
        """
        if not isinstance(event.item, SubAgentFleetRow) or event.item not in self._rows:
            return
        previous_key: Optional[WorkflowSessionKeyDAO] = self._navigation_key
        self._navigation_key = event.item.row.key
        self._navigation_index = self._rows.index(event.item)
        if self._navigation_key != previous_key:
            self.post_message(self.SessionHighlighted(key=self._navigation_key))

    @on(ListView.Selected)
    def _selected(self, event: ListView.Selected) -> None:
        """Forward native click/Enter activation to the application.

        Every row, a summary line included, requests its exact composite key, so
        the agent behind it can always be messaged.

        Args:
            event (ListView.Selected): Activation from this panel's ListView.
        """
        event.stop()
        if isinstance(event.item, SubAgentFleetRow):
            self.post_message(self.SessionSelected(key=event.item.row.key))

    @on(PinnedOrchestratorLine.Clicked)
    def _select_pinned_orchestrator(self, event: PinnedOrchestratorLine.Clicked) -> None:
        """Select the pinned orchestrator and focus the list, as a click on its row does.

        Args:
            event (PinnedOrchestratorLine.Clicked): Click on this panel's pinned line.
        """
        event.stop()
        self.focus_sessions()
        self.post_message(self.SessionSelected(key=event.key))

    @on(FleetSessionList.KeyRequested)
    def _handle_list_key(self, event: FleetSessionList.KeyRequested) -> None:
        """Apply Right, Left or Ctrl+G to the highlighted row's summary line, if it has one.

        Left also works on a sub-agent row: it hides the rows and highlights their line.

        Args:
            event (FleetSessionList.KeyRequested): Key pressed in this panel's list.
        """
        event.stop()
        highlighted: Optional[ListItem] = self._list.highlighted_child
        if not isinstance(highlighted, SubAgentFleetRow):
            return
        line: Optional[SubAgentFleetRow] = self._summary_line_of(row=highlighted.row)
        if line is None:
            return
        if event.action == "visualize":
            if line.row.has_visualizer:
                self.post_message(
                    self.VisualizerRequested(parent_session_id=line.row.key.orchestrator_session_id)
                )
            return
        if event.action == "hide":
            self._list.index = self._rows.index(line)
        self.post_message(self.SubAgentsToggled(key=line.row.key, shown=event.action == "show"))

    def _summary_line_of(self, *, row: WorkflowSessionRowDAO) -> Optional[SubAgentFleetRow]:
        """Return the summary line of a row's workflow, or None when it has none.

        Args:
            row (WorkflowSessionRowDAO): A summary line or one of its sub-agents.
        """
        orchestrator: Optional[SubAgentFleetRow] = self._orchestrator_row_of(row=row, listed_rows=self._rows)
        if orchestrator is None or orchestrator.row.sub_agent_counts is None:
            return None
        return orchestrator

    @staticmethod
    def _orchestrator_row_of(
        *, row: WorkflowSessionRowDAO, listed_rows: list[SubAgentFleetRow]
    ) -> Optional[SubAgentFleetRow]:
        """Return the orchestrator row of a row's workflow, or None when it is not listed.

        Args:
            row (WorkflowSessionRowDAO): An orchestrator row or one of its sub-agents.
            listed_rows (list[SubAgentFleetRow]): Rows to search.
        """
        group: tuple[str, str] = (row.key.orchestrator_session_id, row.key.attached_dispatch_id)
        return next(
            (
                item
                for item in listed_rows
                if item.row.role == "orchestrator"
                and (item.row.key.orchestrator_session_id, item.row.key.attached_dispatch_id) == group
            ),
            None,
        )
