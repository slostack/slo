"""AgentPane — preview the highlighted agent below the list (spec 124.a.1 §5.9, §6.7).

The pane is told which agent is wanted and then receives progress. It never shows one
agent's text under another agent's highlight: a new agent gets a new transcript, and
progress of an agent that is no longer wanted is dropped. It reads no files.
"""

from __future__ import annotations

from typing import Optional

from textual import on
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

from src.tui.workflows.dao import ProgressViewportDAO, SessionProgressSnapshotDAO, WorkflowSessionKeyDAO
from src.tui.workflows.progress_transcript import PROGRESS_RESET_VIEW_NOTICE, ProgressTranscript

__all__ = ["AgentPane"]

LOADING_NOTICE: str = "Loading progress…"
"""Shown from the moment another agent is wanted until its first progress arrives."""


class AgentPane(Vertical):
    """Preview the highlighted agent.

    Invariant: the transcript is visible only while it belongs to the wanted agent.
    """

    def __init__(self) -> None:
        """Create the pane without an agent, a notice or a transcript."""
        super().__init__()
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
        """Yield the notice line; the transcript is mounted with an agent's first progress."""
        yield self._notice

    def show_agent(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Make this the wanted agent and hide the previous one's transcript at once.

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

    async def apply_progress(self, *, snapshot: SessionProgressSnapshotDAO) -> None:
        """Paint the wanted agent's progress; drop any other agent's.

        WHO: ``VisualizerObservationSink``, one call at a time, from the coordinator's read loop.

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
        await self.mount(transcript)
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
