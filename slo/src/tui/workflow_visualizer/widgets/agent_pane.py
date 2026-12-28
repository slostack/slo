"""AgentPane — show the highlighted agent below the list (specs 124.a.1 §6.7 and 124.a.2 §6.2).

The pane is told which agent is wanted and which of its three views is visible: the
preview, the error output or the details. Then it receives their content. It never shows
one agent's text under another agent's highlight: a new agent empties every view, and
content of an agent that is no longer wanted is dropped. It reads no files.
"""

from __future__ import annotations

import asyncio
from typing import Optional

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.widgets import ContentSwitcher, RichLog, Static

from src.tui.workflow_visualizer.dao import AgentDetailsDAO, AgentErrorOutputDAO, AgentPaneView
from src.tui.workflows.dao import ProgressViewportDAO, SessionProgressSnapshotDAO, WorkflowSessionKeyDAO
from src.tui.workflows.progress_transcript import PROGRESS_RESET_VIEW_NOTICE, ProgressTranscript

__all__ = ["AgentPane"]

LOADING_NOTICE: str = "Loading progress…"
"""Shown from the moment another agent is wanted until its first progress arrives."""

_VIEW_WIDGET_IDS: dict[AgentPaneView, str] = {
    "preview": "agent-pane-preview",
    "error_output": "agent-error-output",
    "details": "agent-details",
}
"""Widget the switcher shows for each view."""

_VIEW_TITLES: dict[AgentPaneView, str] = {"error_output": "Error output", "details": "Details"}
"""Title of each view that has one; the preview needs none."""

_FACT_LABEL_WIDTH: int = 21
"""Columns a fact's label takes, so that all values line up."""

_CONTROL_CHARACTER_MARKS: dict[int, str] = {
    code: "\N{REPLACEMENT CHARACTER}" for code in (*range(0x20), *range(0x7F, 0xA0)) if code != ord("\t")
}
"""Marks for the control characters that Rich's ANSI decoder leaves in a line."""


def _short_name(*, key: WorkflowSessionKeyDAO) -> str:
    """Return the first 8 characters of the agent's session ID."""
    return key.session_id[:8]


class _ErrorOutputView(RichLog):
    """Show one agent's captured stderr unwrapped, and keep the reader's place.

    Invariant: the log holds exactly ``_painted_lines``, or nothing when that is None.
    """

    def __init__(self) -> None:
        """Create the view empty; its first content opens at the end."""
        super().__init__(
            min_width=1, wrap=False, markup=False, auto_scroll=False, id=_VIEW_WIDGET_IDS["error_output"]
        )
        self._painted_lines: Optional[tuple[str, ...]] = None
        # Updated only when the log scrolls, so it survives a change of its content or height.
        self._is_reader_at_end: bool = True

    def on_mount(self) -> None:
        """Note after every scroll whether the reader is at the end."""
        self.watch(obj=self, attribute_name="scroll_y", callback=self._remember_reader_at_end, init=False)

    def on_resize(self, event: events.Resize) -> None:
        """Write deferred lines natively, then follow the end again if the reader was there.

        Args:
            event (events.Resize): Native resize event.
        """
        super().on_resize(event)
        if self._is_reader_at_end:
            ProgressViewportDAO().restore(log=self)

    def empty(self) -> None:
        """Forget the previous agent's lines, so the next content opens at the end."""
        self.clear()
        self.scroll_home(animate=False, force=True, immediate=True)
        self._painted_lines = None
        self._is_reader_at_end = True

    def paint(self, *, error_output: AgentErrorOutputDAO) -> None:
        """Write only what changed: nothing, the added lines, or everything.

        Args:
            error_output (AgentErrorOutputDAO): Complete error output of the wanted agent.
        """
        lines: tuple[str, ...] = error_output.lines or (
            f"No error output from {_short_name(key=error_output.key)}.",
        )
        painted: tuple[str, ...] = self._painted_lines or ()
        if lines == painted:
            return
        viewport: ProgressViewportDAO = (
            ProgressViewportDAO() if self._is_reader_at_end else ProgressViewportDAO.capture(log=self)
        )
        if lines[: len(painted)] != painted:
            self.clear()
            painted = ()
        for line in lines[len(painted) :]:
            self.write(self._build_line(line=line))
        self._painted_lines = lines
        self.call_after_refresh(viewport.restore, log=self)

    @staticmethod
    def _build_line(*, line: str) -> Text:
        """Turn colour codes into colours and keep every other code away from the terminal.

        Args:
            line (str): One captured line.

        Returns:
            Text: The line without any control character except tabs.
        """
        text: Text = Text.from_ansi(line)
        # Same length, so the colours stay where they are.
        text.plain = text.plain.translate(_CONTROL_CHARACTER_MARKS)
        return text

    def _remember_reader_at_end(self) -> None:
        """Note whether the last scroll left the reader at the end of the log."""
        self._is_reader_at_end = ProgressViewportDAO.capture(log=self).following


class _DetailsView(VerticalScroll):
    """Show how one agent was started and how it ended, wrapped to the pane's width."""

    def __init__(self) -> None:
        """Create the view empty."""
        super().__init__(id=_VIEW_WIDGET_IDS["details"])
        self._text: Static = Static(markup=False)
        self._painted_details: Optional[AgentDetailsDAO] = None

    def compose(self) -> ComposeResult:
        """Yield the one text that scrolls."""
        yield self._text

    def empty(self) -> None:
        """Forget the previous agent's details, so the next ones open at the top."""
        self._painted_details = None
        self._text.update("")
        self.scroll_home(animate=False, force=True, immediate=True)

    def paint(self, *, details: AgentDetailsDAO) -> None:
        """Replace the text when the details changed; the scroll position stays.

        Args:
            details (AgentDetailsDAO): Details of the wanted agent.
        """
        if details == self._painted_details:
            return
        self._painted_details = details
        self._text.update(self._build_text(details=details))

    @classmethod
    def _build_text(cls, *, details: AgentDetailsDAO) -> Content:
        """Return the facts and, for a recorded launch, both prompts; all of it literal.

        Args:
            details (AgentDetailsDAO): Details to show.

        Returns:
            Content: One line per fact, then the prompts under their headings.
        """
        facts: list[Content] = [
            Content.assemble((fact.label.ljust(_FACT_LABEL_WIDTH), "$text-dim"), Content(fact.value))
            for fact in details.facts
        ]
        if not details.is_launch_recorded:
            name: str = _short_name(key=details.key)
            return Content("\n").join([Content(f"No launch details recorded for {name}."), *facts])
        return Content("\n").join(
            [
                *facts,
                Content.styled("─ Prompt ─", "$text-dim"),
                Content(details.prompt or "(empty)"),
                Content.styled("─ System prompt ─", "$text-dim"),
                Content.styled(details.system_prompt_preview or "(empty)", "$text-dim"),
            ]
        )


class AgentPane(Vertical):
    """Show one of three views of the highlighted agent.

    Invariant: a view shows only content of the wanted agent.
    """

    def __init__(self) -> None:
        """Create the pane with an empty preview, without an agent."""
        super().__init__()
        self._title: Static = Static(id="agent-pane-title", markup=False)
        self._title.display = False
        self._preview: Vertical = Vertical(id=_VIEW_WIDGET_IDS["preview"])
        self._error_output: _ErrorOutputView = _ErrorOutputView()
        self._details: _DetailsView = _DetailsView()
        self._switcher: ContentSwitcher = ContentSwitcher(initial=_VIEW_WIDGET_IDS["preview"])
        self._view: AgentPaneView = "preview"
        # Newest progress that is not painted yet; it waits while the preview is hidden.
        self._held_progress: Optional[SessionProgressSnapshotDAO] = None
        self._paint_lock: asyncio.Lock = asyncio.Lock()
        self._notice: Static = Static(id="agent-pane-notice", markup=False)
        self._notice.display = False
        self._notice_text: str = ""
        self._agent_key: Optional[WorkflowSessionKeyDAO] = None
        self._transcript: Optional[ProgressTranscript] = None
        # Agent whose progress the transcript shows; None while a wanted agent is loading.
        self._transcript_key: Optional[WorkflowSessionKeyDAO] = None
        self._progress_notice: Optional[str] = None
        # Updated only when the transcript scrolls, so it survives a change of its height.
        self._is_reader_at_end: bool = True

    def compose(self) -> ComposeResult:
        """Yield the title and the three views; the transcript is mounted with the first progress."""
        yield self._title
        with self._switcher:
            with self._preview:
                yield self._notice
            yield self._error_output
            yield self._details

    @property
    def agent_key(self) -> Optional[WorkflowSessionKeyDAO]:
        """Return the wanted agent; None until one was highlighted."""
        return self._agent_key

    @property
    def view(self) -> AgentPaneView:
        """Return the visible view."""
        return self._view

    def show_agent(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Make this the wanted agent and remove the previous one's text at once; the view stays.

        WHO: ``WorkflowVisualizerApp`` when another row is highlighted, before it asks the
            coordinator for that agent's progress.

        Args:
            key (WorkflowSessionKeyDAO): Highlighted agent; the wanted one again changes nothing.
        """
        if key == self._agent_key:
            return
        self._agent_key = key
        self._transcript_key = None
        if self._transcript is not None:
            self._transcript.display = False
        self._show_notice(text=LOADING_NOTICE)
        self._error_output.empty()
        self._details.empty()
        self._repaint_title()

    def show(self, *, view: AgentPaneView) -> None:
        """Show this view at once; its content may arrive later.

        Args:
            view (AgentPaneView): View to make visible.
        """
        self._view = view
        self._repaint_title()
        self._switcher.current = _VIEW_WIDGET_IDS[view]
        if view == "preview":
            # A transcript mounted before the preview has its size would open at the top.
            self.call_after_refresh(self._paint_held_progress)

    def toggle(self, *, view: AgentPaneView) -> None:
        """Show the view, or return to the preview when it is already shown.

        Args:
            view (AgentPaneView): View whose key was pressed.
        """
        self.show(view="preview" if view == self._view else view)

    def apply_error_output(self, *, error_output: AgentErrorOutputDAO) -> None:
        """Paint the wanted agent's error output while it is visible; drop any other.

        Args:
            error_output (AgentErrorOutputDAO): Result of a read that may have become outdated.
        """
        if self._is_wanted(key=error_output.key, view="error_output"):
            self._error_output.paint(error_output=error_output)

    def apply_details(self, *, details: AgentDetailsDAO) -> None:
        """Paint the wanted agent's details while they are visible; drop any other.

        Args:
            details (AgentDetailsDAO): Result of a read that may have become outdated.
        """
        if self._is_wanted(key=details.key, view="details"):
            self._details.paint(details=details)

    def _is_wanted(self, *, key: WorkflowSessionKeyDAO, view: AgentPaneView) -> bool:
        """Return whether this agent's view is what the user looks at now."""
        return key == self._agent_key and view == self._view

    def _repaint_title(self) -> None:
        """Name the visible view and its agent; the preview has no title."""
        title: Optional[str] = _VIEW_TITLES.get(self._view)
        self._title.display = title is not None and self._agent_key is not None
        if title is not None and self._agent_key is not None:
            self._title.update(f"{title} · {_short_name(key=self._agent_key)}")

    async def apply_progress(self, *, snapshot: SessionProgressSnapshotDAO) -> None:
        """Paint the wanted agent's progress, as soon as the preview is visible.

        WHO: ``VisualizerObservationSink``, one call at a time, from the coordinator's read loop.

        Args:
            snapshot (SessionProgressSnapshotDAO): Progress of the agent that was read. It holds
                the whole transcript, so only the newest one matters.
        """
        self._held_progress = snapshot
        await self._paint_held_progress()

    async def _paint_held_progress(self) -> None:
        """Paint the newest progress unless the preview is hidden or it was painted already.

        The return of the preview and a delivery can overlap; without the lock both would
        mount a transcript.
        """
        async with self._paint_lock:
            if self._view != "preview" or self._held_progress is None:
                return
            snapshot, self._held_progress = self._held_progress, None
            await self._paint_progress(snapshot=snapshot)

    async def _paint_progress(self, *, snapshot: SessionProgressSnapshotDAO) -> None:
        """Paint the wanted agent's progress; drop any other agent's.

        Args:
            snapshot (SessionProgressSnapshotDAO): Progress of the agent that was read.
        """
        if snapshot.key != self._agent_key:
            return
        if self._transcript_key != snapshot.key and not await self._mount_transcript(key=snapshot.key):
            return
        if self._transcript is None:
            return
        self._progress_notice = snapshot.notice
        self._transcript.apply_snapshot(snapshot=snapshot)
        self._repaint_notice()

    async def _mount_transcript(self, *, key: WorkflowSessionKeyDAO) -> bool:
        """Replace the previous agent's transcript with an empty one that starts at the end.

        Args:
            key (WorkflowSessionKeyDAO): Agent the new transcript is for.

        Returns:
            bool: False when another agent was wanted meanwhile, even if this one is wanted
                again: the coordinator then reads again, and a transcript hidden before its
                first layout would not start at the end.
        """
        previous: Optional[ProgressTranscript] = self._transcript
        transcript: ProgressTranscript = ProgressTranscript(
            id="agent-preview", viewport=ProgressViewportDAO()
        )
        self._transcript = transcript
        if previous is not None:
            await previous.remove()
        await self._preview.mount(transcript)
        self._is_reader_at_end = True
        self.watch(
            obj=transcript, attribute_name="scroll_y", callback=self._remember_reader_at_end, init=False
        )
        if key != self._agent_key or not transcript.display:
            return False
        self._transcript_key = key
        return True

    def _remember_reader_at_end(self) -> None:
        """Note whether the last scroll left the reader at the end of the transcript."""
        if self._transcript is not None:
            self._is_reader_at_end = self._transcript.capture_viewport().following

    @on(ProgressTranscript.LayoutChanged)
    def _keep_reader_at_end(self, event: ProgressTranscript.LayoutChanged) -> None:
        """Follow the end again after the list or the notice line took lines from the transcript.

        Losing a line moves the end away without scrolling, which would otherwise look as if
        the reader had scrolled up. A reader above the end keeps the same top line anyway.

        Args:
            event (ProgressTranscript.LayoutChanged): Resize reported by a transcript.
        """
        event.stop()
        if self._is_reader_at_end and self._transcript is not None and self._transcript.is_live:
            ProgressViewportDAO().restore(log=self._transcript)

    @on(ProgressTranscript.ResetNoticeChanged)
    def _repaint_reset_notice(self, event: ProgressTranscript.ResetNoticeChanged) -> None:
        """Show or hide the reset notice of the visible transcript.

        Args:
            event (ProgressTranscript.ResetNoticeChanged): Change reported by a transcript.
        """
        event.stop()
        if self._transcript_key is not None:
            self._repaint_notice()

    def _repaint_notice(self) -> None:
        """Join the notices that apply to the visible transcript."""
        is_reset: bool = self._transcript is not None and self._transcript.is_reset_notice_visible
        notices: tuple[Optional[str], ...] = (
            PROGRESS_RESET_VIEW_NOTICE if is_reset else None,
            self._progress_notice,
        )
        self._show_notice(text=" · ".join(notice for notice in notices if notice))

    def _show_notice(self, *, text: str) -> None:
        """Paint the notice line, or hide it when there is nothing to say.

        Args:
            text (str): Complete literal line.
        """
        if text == self._notice_text:
            return
        self._notice_text = text
        self._notice.update(text)
        self._notice.display = bool(text)
