"""WorkflowVisualizerApp — the second window that shows one workflow (spec 124.a.1 §6.8).

The app only assembles shared parts: the main app's session list, its refresh coordinator,
its transcript and its progress dialog, fed by a source that reads one workflow. It owns the
keys, the header text and whether the user wants to follow. The dialog's message box sends as
the visualizer's own user (spec 124.a.4). The app never starts or stops an agent.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import ClassVar, Optional

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.content import Content
from textual.widgets import Static
from textual.worker import Worker

from src.channels.gateway import ChannelGateway
from src.tui.channel.agent_messenger import AgentMessenger
from src.tui.components.agent_composer.component import AgentComposerComponent
from src.tui.components.workflow_progress.component import WorkflowProgressComponent
from src.tui.components.workflow_progress.list_projection import AllAgentsProjector
from src.tui.theme import DEFAULT_SLO_THEME_NAME, SLO_THEMES
from src.tui.widgets.sub_agent_fleet_panel import SubAgentFleetPanel
from src.tui.workflow_visualizer.channel import VisualizerChannel
from src.tui.workflow_visualizer.dao import AgentPaneView
from src.tui.workflow_visualizer.observation_sink import VisualizerObservationSink
from src.tui.workflow_visualizer.source import WorkflowVisualizerSource
from src.tui.workflow_visualizer.widgets.agent_pane import AgentPane
from src.tui.workflow_visualizer.widgets.workflow_header import WorkflowHeader
from src.tui.workflow_visualizer_loader import (
    WorkflowVisualizerConfigDAO,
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

__all__ = ["FOOTER_KEYS", "WorkflowVisualizerApp"]

FOOTER_KEYS: tuple[tuple[str, str], ...] = (
    ("Enter", "open and message"),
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


class WorkflowVisualizerApp(App[None]):
    """Show one workflow; implements WorkflowProgressHost."""

    CSS_PATH = "app.tcss"

    # Nothing is focused before the first rows: ``_sessions_painted`` focuses the list on the
    # first result with rows, by which time its first row is highlighted. Textual's default
    # would focus the still empty list at mount, where Enter selects nothing.
    AUTO_FOCUS: ClassVar[Optional[str]] = None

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
        config: WorkflowVisualizerConfigDAO,
        loader: Optional[WorkflowVisualizerLoader] = None,
        gateway: Optional[ChannelGateway] = None,
        theme_name: str = DEFAULT_SLO_THEME_NAME,
    ) -> None:
        """Assemble the widgets and the source; nothing is read before the app mounts.

        Args:
            config (WorkflowVisualizerConfigDAO): Session reference and refresh options.
            loader (Optional[WorkflowVisualizerLoader], optional): Reader of the workflow's
                files; one over the default history store when None.
            gateway (Optional[ChannelGateway], optional): Unopened message queue; the default
                queue when None. It is opened with the first dialog and closed on quit.
            theme_name (str, optional): Slo theme to start in. Defaults to the main app's default.
        """
        super().__init__()
        for theme in SLO_THEMES:
            self.register_theme(theme)
        self.theme = theme_name
        self._config: WorkflowVisualizerConfigDAO = config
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
        self._gateway: ChannelGateway = gateway if gateway is not None else ChannelGateway.at_default_path()
        # Both None until the first dialog, so a user who only watches never opens the queue.
        self._message_channel: Optional[VisualizerChannel] = None
        self._messenger: Optional[AgentMessenger] = None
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

    def on_sub_agent_fleet_panel_session_selected(self, message: SubAgentFleetPanel.SessionSelected) -> None:
        """Open the dialog of the row the user activated with Enter or a click.

        Args:
            message (SubAgentFleetPanel.SessionSelected): Selected agent.
        """
        if self._coordinator is None:
            return
        self._coordinator.select(key=message.key)

    async def on_session_progress_screen_minimized(self, message: SessionProgressScreen.Minimized) -> None:
        """Close the dialog on Escape or Minimize; the agent keeps running.

        A late message from a dialog that already closed, or that another one covers, is ignored.

        Args:
            message (SessionProgressScreen.Minimized): Minimize intent of one dialog.
        """
        if self._coordinator is None or not message.screen.is_live or self.screen is not message.screen:
            return
        await self._coordinator.dismiss_progress()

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
        """Join observation and close the message channel before Textual removes the widgets.

        A late read would paint into them, and a late notice would need the screen. Each step
        runs even when the one before it fails.
        """
        try:
            await self._close_observation()
        finally:
            try:
                await self._close_message_channel()
            finally:
                await super()._shutdown()

    async def _close_observation(self) -> None:
        """Stop reading; may be called repeatedly. No agent is stopped."""
        if self._coordinator is not None:
            await self._coordinator.close()

    async def _close_message_channel(self) -> None:
        """Close the visualizer's user and the queue, if a dialog was ever opened."""
        if self._message_channel is not None:
            await self._message_channel.close()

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
            self._coordinator.request_last_read()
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
        """Allow a dialog unless an unrelated modal is active.

        Args:
            current (Optional[SessionProgressScreen]): Dialog already open; it never blocks its
                own replacement.

        Returns:
            bool: False while another modal covers the base screen.
        """
        return not (len(self.screen_stack) > 1 and self.screen is not current)

    def is_active_progress(self, *, screen: SessionProgressScreen) -> bool:
        """Return whether ``screen`` is the active (top) screen.

        Args:
            screen (SessionProgressScreen): Dialog to compare.
        """
        return self.screen is screen

    def present_progress(
        self, *, screen: SessionProgressScreen, on_closed: Callable[[None], None]
    ) -> Awaitable[None]:
        """Push the dialog with its closing callback.

        Args:
            screen (SessionProgressScreen): Dialog to present.
            on_closed (Callable[[None], None]): Callback after it left the stack.

        Returns:
            Awaitable[None]: Done once the dialog is mounted.
        """
        return self.push_screen(screen=screen, callback=on_closed)

    def progress_composer_for(self, *, key: WorkflowSessionKeyDAO) -> Optional[AgentComposerComponent]:
        """Build the message box for one agent's dialog.

        Args:
            key (WorkflowSessionKeyDAO): Agent being opened.

        Returns:
            Optional[AgentComposerComponent]: A message box that sends as the visualizer's user;
                never None here.
        """
        return AgentComposerComponent.for_session(
            key=key,
            messenger=self._get_or_create_messenger(orchestrator_session_id=key.orchestrator_session_id),
        )

    def _get_or_create_messenger(self, *, orchestrator_session_id: str) -> AgentMessenger:
        """Return this window's one messenger, built with its channel for the first dialog.

        Building opens no queue; the message box's first refresh does.

        Args:
            orchestrator_session_id (str): Workflow the visualizer's user belongs to. It comes from
                a row, because the command line may hold a session name instead of an ID.

        Returns:
            AgentMessenger: The same messenger on every call.
        """
        if self._messenger is None:
            self._message_channel = VisualizerChannel(
                gateway=self._gateway,
                orchestrator_session_id=orchestrator_session_id,
                show_notice=self._show_channel_notice,
            )
            self._messenger = AgentMessenger(gateway=self._gateway, sender=self._message_channel)
        return self._messenger

    def _show_channel_notice(self, message: str) -> None:
        """Show a notice an agent sent to the visualizer's user.

        Args:
            message (str): Notice text, painted literally.
        """
        self.notify_progress(message=message)

    def sidebar_view_for(self, *, key: WorkflowSessionKeyDAO) -> Optional[SidebarViewDAO]:
        """Return no sidebar view; a visualizer never lists a sidebar discussion.

        Args:
            key (WorkflowSessionKeyDAO): Agent being opened.
        """
        return None

    def present_confirmation(
        self, *, screen: AbortConfirmationScreen, on_closed: Callable[[Optional[bool]], None]
    ) -> None:
        """Push an abort confirmation; unreachable, because no agent here has an abort target.

        Args:
            screen (AbortConfirmationScreen): Confirmation to present.
            on_closed (Callable[[Optional[bool]], None]): Result callback.
        """
        self.push_screen(screen=screen, callback=on_closed)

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
        """Stop reading for a dialog whose row now names another run, and tell the user.

        WHO: The shared adapter, while it paints a new list and just before it closes the dialog.

        Args:
            key (WorkflowSessionKeyDAO): Agent whose execution changed.
        """
        if self._coordinator is not None:
            self._coordinator.invalidate_selection()
        self.notify_progress(message=f"Session execution changed; select {key.session_id} again.")

    def child_abort_confirmed(self, *, target: ChildAbortTargetDAO) -> None:
        """Do nothing; the visualizer never aborts an agent.

        Args:
            target (ChildAbortTargetDAO): Agent whose abort was confirmed.
        """
