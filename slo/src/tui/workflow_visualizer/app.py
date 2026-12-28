"""WorkflowVisualizerApp — the second window that shows one workflow (spec 124.a.1 §6.8).

The app only assembles shared parts: the main app's session list, its refresh coordinator
and its transcript, fed by a source that reads one workflow. It owns the keys, the header
text and whether the user wants to follow. It never starts, stops or messages an agent.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, ClassVar, Optional

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.content import Content
from textual.widgets import Static
from textual.worker import Worker

from src.tui.components.workflow_progress.component import WorkflowProgressComponent
from src.tui.components.workflow_progress.list_projection import AllAgentsProjector
from src.tui.theme import DEFAULT_SLO_THEME_NAME, SLO_THEMES
from src.tui.widgets.sub_agent_fleet_panel import SubAgentFleetPanel
from src.tui.workflow_visualizer.dao import AgentPaneView
from src.tui.workflow_visualizer.observation_sink import VisualizerObservationSink
from src.tui.workflow_visualizer.source import WorkflowVisualizerSource
from src.tui.workflow_visualizer.widgets.agent_pane import AgentPane
from src.tui.workflow_visualizer.widgets.workflow_header import WorkflowHeader
from src.tui.workflow_visualizer_loader import (
    HeadlessWorkflowVisualizerConfigDAO,
    WorkflowVisualizerLoader,
)
from src.tui.workflows.abort_confirmation_screen import AbortConfirmationScreen
from src.tui.workflows.dao import (
    ChildAbortTargetDAO,
    SidebarViewDAO,
    SubAgentCountsDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionSnapshotDAO,
)
from src.tui.workflows.progress_coordinator import WorkflowProgressCoordinator
from src.tui.workflows.session_progress_screen import SessionProgressScreen

if TYPE_CHECKING:
    from src.tui.components.agent_composer.component import AgentComposerComponent

__all__ = ["FOOTER_KEYS", "WorkflowVisualizerApp"]

FOOTER_KEYS: tuple[tuple[str, str], ...] = (
    ("i", "details"),
    ("d", "error output"),
    ("f", "follow"),
    ("q", "quit"),
)
"""Keys the footer names, in order, each with what it does; ``r`` works without being listed."""

FINISHED_NOTICE: str = "Workflow finished. Press r to read it again."
"""Shown when the user presses ``f`` although nothing can change any more."""

LOADING_SUMMARY: str = "loading…"
"""Header summary until the first read returns."""

_SESSION_LABEL_LENGTH: int = 8
"""Characters of the orchestrator's ID the header shows."""

_NO_DIALOG_YET: str = "The visualizer opens no dialog"
"""Raised by host methods that cannot run while ``may_open_progress`` refuses every dialog."""


class WorkflowVisualizerApp(App[None]):
    """Show one workflow; implements WorkflowProgressHost."""

    CSS_PATH = "app.tcss"

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(key="q", action="quit", description="quit"),
        Binding(key="r", action="refresh", description="refresh"),
        Binding(key="f", action="toggle_follow", description="follow"),
        Binding(key="i", action="toggle_view('details')", description="details"),
        Binding(key="d", action="toggle_view('error_output')", description="error output"),
    ]

    def __init__(
        self,
        *,
        config: HeadlessWorkflowVisualizerConfigDAO,
        loader: Optional[WorkflowVisualizerLoader] = None,
        theme_name: str = DEFAULT_SLO_THEME_NAME,
    ) -> None:
        """Assemble the widgets and the source; nothing is read before the app mounts.

        Args:
            config (HeadlessWorkflowVisualizerConfigDAO): Session reference and refresh options.
            loader (Optional[WorkflowVisualizerLoader], optional): Reader of the workflow's
                files; one over the default history store when None.
            theme_name (str, optional): Slo theme to start in. Defaults to the main app's default.
        """
        super().__init__()
        for theme in SLO_THEMES:
            self.register_theme(theme)
        self.theme = theme_name
        self._config: HeadlessWorkflowVisualizerConfigDAO = config
        self._source: WorkflowVisualizerSource = WorkflowVisualizerSource(
            loader=loader if loader is not None else WorkflowVisualizerLoader(config=config)
        )
        self._header: WorkflowHeader = WorkflowHeader()
        self._component: WorkflowProgressComponent = WorkflowProgressComponent(
            host=self,
            panel=SubAgentFleetPanel(session_label="short"),
            projector=AllAgentsProjector(),
        )
        self._pane: AgentPane = AgentPane()
        # Latest read of the error output or the details; None until one was needed.
        self._pane_read: Optional[Worker[None]] = None
        self._coordinator: Optional[WorkflowProgressCoordinator] = None
        # The user's wish; a finished workflow is not refreshed even while it is True.
        self._wants_follow: bool = config.follow
        self._was_finished: bool = False
        # Latest snapshot the list shows; None until the first read returns.
        self._painted_sessions: Optional[WorkflowSessionSnapshotDAO] = None
        self._was_list_focused: bool = False

    def compose(self) -> ComposeResult:
        """Yield the header, the shared list, the lower pane and the key footer."""
        yield self._header
        yield self._component
        yield self._pane
        yield Static(content=self._build_footer(), id="visualizer-footer")

    def on_mount(self) -> None:
        """Connect the shared list and the pane to a coordinator and request the first read."""
        self._show_header()
        self._coordinator = WorkflowProgressCoordinator(
            service=self._source,
            sink=VisualizerObservationSink(
                list_sink=self._component.bind_observation(),
                pane=self._pane,
                sessions_painted=self._sessions_painted,
            ),
            schedule=self.set_interval,
            refresh_interval_seconds=self._config.refresh_seconds,
        )
        self._coordinator.start(following=self._wants_follow)

    @on(SubAgentFleetPanel.SessionHighlighted)
    def _preview_highlighted_agent(self, event: SubAgentFleetPanel.SessionHighlighted) -> None:
        """Clear the pane for the newly highlighted agent, then have what it shows read.

        Args:
            event (SubAgentFleetPanel.SessionHighlighted): Highlight change of the shared list.
        """
        self._pane.show_agent(key=event.key)
        if self._coordinator is not None:
            self._coordinator.preview(key=event.key)
        self._start_pane_read()

    def action_toggle_view(self, view: AgentPaneView) -> None:
        """Show this view of the highlighted agent, or the preview when it is already shown.

        Args:
            view (AgentPaneView): View whose key was pressed; Textual passes it by position.
        """
        if self._pane.agent_key is None:
            return
        self._pane.toggle(view=view)
        self._start_pane_read()

    def _start_pane_read(self) -> None:
        """Read the visible view for the highlighted agent; replaces an older read.

        The preview is not read here: the coordinator delivers it.
        """
        key: Optional[WorkflowSessionKeyDAO] = self._pane.agent_key
        if key is None or self._pane.view == "preview":
            return
        self._pane_read = self.run_worker(
            work=self._read_pane_view(key=key, view=self._pane.view), group="agent-pane-view", exclusive=True
        )

    def _refresh_pane_view(self) -> None:
        """Read the visible view again, unless a read is still running.

        A file that takes longer to read than the refresh interval would otherwise be
        cancelled every time and never shown.
        """
        if self._pane_read is None or self._pane_read.is_finished:
            self._start_pane_read()

    async def _read_pane_view(self, *, key: WorkflowSessionKeyDAO, view: AgentPaneView) -> None:
        """Read one view of one agent and hand it to the pane, which drops an outdated result.

        Args:
            key (WorkflowSessionKeyDAO): Agent highlighted when the read started.
            view (AgentPaneView): View visible when the read started.
        """
        if view == "error_output":
            self._pane.apply_error_output(error_output=await self._source.load_error_output(key=key))
        elif view == "details":
            self._pane.apply_details(details=await self._source.load_agent_details(key=key))

    def action_refresh(self) -> None:
        """Read the workflow once now, whether or not the window follows."""
        if self._coordinator is not None:
            self._coordinator.request_refresh()

    def action_toggle_follow(self) -> None:
        """Turn refreshing off or on; a finished workflow only explains why it does not refresh."""
        if self._source.is_workflow_finished:
            self.notify_progress(message=FINISHED_NOTICE)
            return
        self._wants_follow = not self._wants_follow
        if self._coordinator is not None:
            self._coordinator.set_following(following=self._wants_follow)
        self._show_header()

    async def _shutdown(self) -> None:
        """Join observation before Textual removes the widgets a late read would paint into.

        Whatever else must close while the widgets still exist belongs after
        ``_close_observation``.
        """
        try:
            await self._close_observation()
        finally:
            await super()._shutdown()

    async def _close_observation(self) -> None:
        """Stop reading; may be called repeatedly. No agent is stopped."""
        if self._coordinator is not None:
            await self._coordinator.close()

    def _sessions_painted(self, snapshot: WorkflowSessionSnapshotDAO) -> None:
        """Bring following, the header and the first focus in line with the rows the list shows now.

        WHO: ``VisualizerObservationSink``, right after every list paint.

        Args:
            snapshot (WorkflowSessionSnapshotDAO): Rows and notice just painted.
        """
        self._painted_sessions = snapshot
        self._stop_following_when_finished()
        self._show_header()
        if snapshot.rows and not self._was_list_focused:
            self._was_list_focused = True
            self._component.focus_sessions()
        self._refresh_pane_view()

    def _stop_following_when_finished(self) -> None:
        """Refresh on the timer only while the user wants it and an agent can still change.

        A workflow that just finished is read once more, because its end can be reported
        shortly before the last transcript lines are on disk.
        """
        if self._coordinator is None:
            return
        is_finished: bool = self._source.is_workflow_finished
        self._coordinator.set_following(following=self._wants_follow and not is_finished)
        if is_finished and not self._was_finished:
            self._coordinator.request_refresh()
        self._was_finished = is_finished

    def _show_header(self) -> None:
        """Paint the header for the latest snapshot and follow state."""
        self._header.show_workflow(
            session_label=self._build_session_label(),
            summary=self._build_summary(),
            notice=self._painted_sessions.notice if self._painted_sessions is not None else None,
        )

    def _build_session_label(self) -> str:
        """Return the short orchestrator ID, or the requested session until a read listed one."""
        if self._painted_sessions is None or not self._painted_sessions.rows:
            return self._config.session_reference
        return self._painted_sessions.rows[0].key.orchestrator_session_id[:_SESSION_LABEL_LENGTH]

    def _build_summary(self) -> str:
        """Return the follow state, when it is not plain following, and the agent counts."""
        if self._painted_sessions is None:
            return LOADING_SUMMARY
        counts: str = SubAgentCountsDAO.from_statuses(
            statuses=(row.status for row in self._painted_sessions.rows)
        ).as_text(running_label="running", empty_text="")
        return " · ".join(part for part in (self._build_follow_state(), counts) if part)

    def _build_follow_state(self) -> str:
        """Return ``finished``, ``follow off``, or nothing while the window follows."""
        if self._source.is_workflow_finished:
            return "finished"
        return "" if self._wants_follow else "follow off"

    @staticmethod
    def _build_footer() -> Content:
        """Return the footer line, with every key in the theme's shortcut colour."""
        return Content(" · ").join(
            Content.assemble((key, "$shortcut-key"), f" {description}") for key, description in FOOTER_KEYS
        )

    # ── WorkflowProgressHost ─────────────────────────────────────────────────

    def may_open_progress(self, *, current: Optional[SessionProgressScreen]) -> bool:
        """Refuse every dialog, so the shared adapter never builds one.

        Args:
            current (Optional[SessionProgressScreen]): Dialog already open; there is none.
        """
        return False

    def is_active_progress(self, *, screen: SessionProgressScreen) -> bool:
        """Return whether ``screen`` is the active (top) screen.

        Args:
            screen (SessionProgressScreen): Dialog to compare.
        """
        return self.screen is screen

    def present_progress(
        self, *, screen: SessionProgressScreen, on_closed: Callable[[None], None]
    ) -> Awaitable[None]:
        """Refuse a dialog that ``may_open_progress`` never admits.

        Args:
            screen (SessionProgressScreen): Dialog to present.
            on_closed (Callable[[None], None]): Callback after it left the stack.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError(_NO_DIALOG_YET)

    def progress_composer_for(self, *, key: WorkflowSessionKeyDAO) -> Optional["AgentComposerComponent"]:
        """Return no message box; the visualizer sends no messages.

        Args:
            key (WorkflowSessionKeyDAO): Agent being opened.
        """
        return None

    def sidebar_view_for(self, *, key: WorkflowSessionKeyDAO) -> Optional[SidebarViewDAO]:
        """Return no sidebar view; a visualizer never lists a sidebar discussion.

        Args:
            key (WorkflowSessionKeyDAO): Agent being opened.
        """
        return None

    def present_confirmation(
        self, *, screen: AbortConfirmationScreen, on_closed: Callable[[Optional[bool]], None]
    ) -> None:
        """Refuse an abort confirmation; nothing can be aborted from here.

        Args:
            screen (AbortConfirmationScreen): Confirmation to present.
            on_closed (Callable[[Optional[bool]], None]): Result callback.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError(_NO_DIALOG_YET)

    def notify_progress(self, *, message: str, warning: bool = False) -> None:
        """Show one fixed notice, painted literally.

        Args:
            message (str): Notice text.
            warning (bool, optional): Whether it is a warning. Defaults to False.
        """
        self.notify(message=message, severity="warning" if warning else "information", markup=False)

    def return_prompt_focus(self) -> None:
        """Focus the session list; the visualizer has no prompt."""
        self._component.focus_sessions()

    def progress_refresh_text(self) -> str:
        """Return ``Finished``, ``Follow off`` or how often an open dialog is refreshed."""
        if self._source.is_workflow_finished:
            return "Finished"
        if not self._wants_follow:
            return "Follow off"
        return f"Refresh every {self._config.refresh_seconds:g}s"

    def progress_closed(self) -> None:
        """Focus the session list once a dialog left the screen stack."""
        self._component.focus_sessions()

    def progress_incarnation_changed(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Refuse a change of an open dialog's execution; no dialog can be open.

        Args:
            key (WorkflowSessionKeyDAO): Agent whose execution changed.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError(_NO_DIALOG_YET)

    def child_abort_confirmed(self, *, target: ChildAbortTargetDAO) -> None:
        """Do nothing; the visualizer never aborts an agent.

        Args:
            target (ChildAbortTargetDAO): Agent whose abort was confirmed.
        """
