"""SidebarTranscriptPane — presents one sidebar session as the main conversation does.

The pane owns presentation only: a ``ChatTranscriptComponent`` that paints each event
incrementally, and an activity line. It owns no execution and no history. Anything that
arrives before the pane has loaded its stored history is held and presented once, in
order, so the first live turn is never lost and never painted twice.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Optional

from textual.app import ComposeResult
from textual.containers import Vertical

from config.logger import log_error
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.slo_agent.history.transcript import TranscriptEntryDAO
from src.tui.components.chat_transcript.commands import (
    BeginTranscriptRunDAO,
    EchoUserDAO,
    HydrateTranscriptDAO,
    PresentAgentEventDAO,
    ToggleTranscriptDetailsDAO,
    TranscriptNoticeDAO,
)
from src.tui.components.chat_transcript.component import ChatTranscriptComponent, HistoryReader
from src.tui.session_event_presentation import SessionEventPresentation, SessionEventPresentationDAO
from src.tui.sidebar.activity_line import SidebarActivityLine

__all__ = ["SidebarTranscriptPane"]

_PaneStep = Callable[[], Awaitable[None]]

_HISTORY_UNAVAILABLE_NOTICE: str = "(session history unavailable)"
"""Shown when the stored log cannot be read, so a failed read never looks like an empty session."""


class SidebarTranscriptPane(Vertical):
    """Present one sidebar session; owns no execution and no history."""

    def __init__(
        self, *, history_reader: HistoryReader, activity_clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Prepare the pane; nothing is read or painted until it mounts.

        Args:
            history_reader (HistoryReader): Reads the stored entries shown before live events.
            activity_clock (Callable[[], float]): Seconds clock of the activity line.
        """
        super().__init__(id="sidebar-transcript-pane")
        self._history_reader: HistoryReader = history_reader
        self._history_unreadable: bool = False
        self._transcript: ChatTranscriptComponent = ChatTranscriptComponent(history_reader=self._read_history)
        self._activity: SidebarActivityLine = SidebarActivityLine(clock=activity_clock)
        self._held: list[_PaneStep] = []
        self._opening: bool = False
        self._open: bool = False

    @property
    def is_open(self) -> bool:
        """Return whether stored history is shown and live steps now apply at once."""
        return self._open

    def compose(self) -> ComposeResult:
        """Yield the transcript above the activity line."""
        yield self._transcript
        yield self._activity

    def on_mount(self) -> None:
        """Load the stored history without blocking the mount."""
        self.run_worker(self.open_transcript(), name="sidebar-open-transcript", exit_on_error=False)

    async def open_transcript(self) -> None:
        """Load stored entries, then present steps held while loading, in arrival order."""
        if self._opening or self._open:
            return
        self._opening = True
        await self._run(step=self._show_history)
        while self._held:
            step: _PaneStep = self._held.pop(0)
            await self._run(step=step)
        self._open = True

    async def _show_history(self) -> None:
        """Paint the stored entries, or say that they could not be read."""
        await self._transcript.handle(command=HydrateTranscriptDAO())
        if self._history_unreadable:
            await self._transcript.handle(
                command=TranscriptNoticeDAO(content=_HISTORY_UNAVAILABLE_NOTICE, classes="assistant-aborted")
            )

    async def _read_history(self) -> list[TranscriptEntryDAO]:
        """Read the stored entries and remember a failure, which the transcript itself hides."""
        try:
            return await self._history_reader()
        except Exception:
            log_error(msg="sidebar_history_read_failed")
            self._history_unreadable = True
            raise

    async def begin_turn(self, *, text: str) -> None:
        """Start a turn: show the operator's text and the activity line.

        Args:
            text (str): The question or subject the operator sees.
        """
        await self._submit(step=lambda: self._begin_turn(text=text))

    async def present_event(self, *, event: AgentStreamEventDAO) -> None:
        """Paint one live event and update the activity line.

        Args:
            event (AgentStreamEventDAO): The next event of the running turn.
        """
        await self._submit(step=lambda: self._present_event(event=event))

    async def end_turn(self, *, outcome: TurnOutcomeDAO, failure_already_shown: bool) -> None:
        """Hide the activity line; show the failure reason if no event did.

        Args:
            outcome (TurnOutcomeDAO): How the turn ended.
            failure_already_shown (bool): True when a failure event already painted the reason.
        """
        await self._submit(
            step=lambda: self._end_turn(outcome=outcome, failure_already_shown=failure_already_shown)
        )

    def show_waiting_messages(self, *, count: int) -> None:
        """Tell the activity line how many typed messages the agent has not taken yet.

        Args:
            count (int): Messages still waiting.
        """
        self._activity.show_waiting_messages(count=count)

    async def present_note(self, *, text: str) -> None:
        """Write one workflow note or notice line into the transcript.

        Args:
            text (str): The finished note line.
        """
        await self._submit(step=lambda: self._present_note(text=text))

    async def toggle_details(self) -> None:
        """Expand or collapse every block of the transcript."""
        if self._open and self.is_attached:
            await self._transcript.handle(command=ToggleTranscriptDetailsDAO())

    def copy_text(self) -> str:
        """Return the text the copy key takes when no block is focused, as the main conversation does."""
        return self._transcript.logical_copy_text()

    def transcript_text(self) -> str:
        """Return the copyable text of every block, in display order, one block per line."""
        blocks: list[str] = []
        for child in self._transcript.query_one("#transcript-content").children:
            copyable: Optional[Callable[[], str]] = getattr(child, "get_copyable_text", None)
            if copyable is not None:
                blocks.append(copyable())
        return "\n".join(blocks)

    def focus_transcript(self) -> None:
        """Move focus to the scrollable transcript so the keys scroll it."""
        self._transcript.query_one("#transcript-scroll").focus()

    async def _submit(self, *, step: _PaneStep) -> None:
        """Hold a step until the pane is open; run it at once afterwards."""
        if not self._open:
            self._held.append(step)
            return
        await self._run(step=step)

    async def _run(self, *, step: _PaneStep) -> None:
        """Run one step unless the pane has left the screen.

        A paint failure is logged and stops here: it must not end the model stream that
        feeds the pane, nor keep later steps held.
        """
        if not self.is_attached:
            return
        try:
            await step()
        except Exception:  # noqa: BLE001 - presentation never ends the turn it shows
            log_error(msg="sidebar_paint_failed")

    async def _begin_turn(self, *, text: str) -> None:
        """Retire the previous turn's identities, echo the text and start the activity line."""
        await self._transcript.handle(command=BeginTranscriptRunDAO())
        await self._transcript.handle(command=EchoUserDAO(text=text))
        self._activity.start_turn()

    async def _present_note(self, *, text: str) -> None:
        """Show one note line in the style the main conversation uses for notes."""
        await self._transcript.handle(command=TranscriptNoticeDAO(content=text, classes="sub-agent-notice"))

    async def _present_event(self, *, event: AgentStreamEventDAO) -> None:
        """Send any notice, then the event, in the order the main conversation uses."""
        self._activity.observe_event(event=event)
        if event.sub_agent_id is not None:
            return
        presentation: SessionEventPresentationDAO = SessionEventPresentation.build(event=event)
        if presentation.notice is not None:
            await self._transcript.handle(command=presentation.notice)
        if presentation.notice_only:
            return
        await self._transcript.handle(command=PresentAgentEventDAO(event=event))

    async def _end_turn(self, *, outcome: TurnOutcomeDAO, failure_already_shown: bool) -> None:
        """Stop the activity line and show the failure reason when nothing else did."""
        self._activity.stop_turn()
        reason: Optional[str] = outcome.error
        if reason is None or failure_already_shown:
            return
        await self._transcript.handle(
            command=TranscriptNoticeDAO(content=f"(error: {reason})", classes="assistant-aborted")
        )
