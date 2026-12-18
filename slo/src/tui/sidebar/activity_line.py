"""SidebarActivityLine — one line saying what the running sidebar turn is doing now.

The line reads ``Running bash · 12 s · 3.4 KB received``. It follows the turn's events for
the step and byte count, and a one-second timer for the elapsed time, so it keeps changing
even while the model sends nothing (for example a thinking block without readable text).
The clock is injected so tests never sleep.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field
from textual.timer import Timer
from textual.widgets import Static

from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.tui.session_event_presentation import SessionEventPresentation, SessionEventPresentationDAO

__all__ = ["SidebarActivityDAO", "SidebarActivityLine"]

_WAITING_STEP: str = "Waiting for the model"
_THINKING_STEP: str = "Thinking…"
_WRITING_STEP: str = "Writing"
_READING_STEP: str = "Reading the result"
_TICK_SECONDS: float = 1.0
_BYTES_PER_KIB: int = 1024

_TOOL_STEP_KINDS: frozenset[str] = frozenset({"tool_call_start", "tool_call_end", "tool_output_update"})
_TEXT_BYTE_KINDS: frozenset[str] = frozenset({"thinking_delta", "text_delta"})


class SidebarActivityDAO(BaseModel):
    """What the running turn is doing now."""

    model_config = ConfigDict(frozen=True)

    step: str = Field(description="Current step, for example 'Thinking' or 'Running bash'.")
    elapsed_seconds: int = Field(ge=0, description="Whole seconds since the turn started.")
    received_bytes: int = Field(
        ge=0, description="UTF-8 bytes of thinking and answer text received this turn."
    )
    waiting_messages: int = Field(
        default=0, ge=0, description="Messages the agent has not taken into the turn yet."
    )

    def as_text(self) -> str:
        """Return the line as the operator reads it."""
        line: str = f"{self.step} · {self.elapsed_seconds} s · {self._received_text()} received"
        if self.waiting_messages == 0:
            return line
        noun: str = "message" if self.waiting_messages == 1 else "messages"
        return f"{line} · {self.waiting_messages} {noun} waiting"

    def _received_text(self) -> str:
        """Return the byte count in B below one KiB and in KB above it."""
        if self.received_bytes < _BYTES_PER_KIB:
            return f"{self.received_bytes} B"
        return f"{self.received_bytes / _BYTES_PER_KIB:.1f} KB"


class SidebarActivityLine(Static):
    """Show the running turn's step, elapsed time and bytes received."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Start hidden; nothing runs until a turn starts.

        Args:
            clock (Callable[[], float]): Seconds clock; tests inject a fake one.
        """
        super().__init__(markup=False, id="sidebar-activity")
        self._read_clock: Callable[[], float] = clock
        self._started_at: float = 0.0
        self._step: str = _WAITING_STEP
        self._tool_name: str = "tool"
        self._received_bytes: int = 0
        self._waiting_messages: int = 0
        self._timer: Optional[Timer] = None
        self.display = False

    def start_turn(self) -> None:
        """Show the line for a new turn and start its one-second timer."""
        self._started_at = self._read_clock()
        self._step = _WAITING_STEP
        self._received_bytes = 0
        self.display = True
        self._stop_timer()
        self._timer = self.set_interval(_TICK_SECONDS, self._paint)
        self._paint()

    def observe_event(self, *, event: AgentStreamEventDAO) -> None:
        """Update the step and byte count from one event of the turn.

        Args:
            event (AgentStreamEventDAO): Any event of the running turn, including a sub-agent's.
        """
        if event.kind in _TEXT_BYTE_KINDS and event.delta:
            self._received_bytes += len(event.delta.encode("utf-8"))
        step: Optional[str] = self._step_for(event=event)
        if step is not None:
            self._step = step
        self._paint()

    def show_waiting_messages(self, *, count: int) -> None:
        """Show how many typed messages the agent has not taken yet.

        Args:
            count (int): Messages still waiting; ``0`` leaves them off the line.
        """
        self._waiting_messages = count
        self._paint()

    def stop_turn(self) -> None:
        """Hide the line and stop its timer; the turn is over."""
        self._stop_timer()
        self._waiting_messages = 0
        self.display = False

    def on_unmount(self) -> None:
        """Stop the timer so no callback outlives the widget."""
        self._stop_timer()

    def activity(self) -> SidebarActivityDAO:
        """Return the activity as of the injected clock."""
        elapsed: int = max(0, int(self._read_clock() - self._started_at))
        return SidebarActivityDAO(
            step=self._step,
            elapsed_seconds=elapsed,
            received_bytes=self._received_bytes,
            waiting_messages=self._waiting_messages,
        )

    def _paint(self) -> None:
        """Repaint the line from the current activity."""
        if not self.display:
            return
        self.update(self.activity().as_text())

    def _stop_timer(self) -> None:
        """Stop and forget the timer, if one runs."""
        if self._timer is None:
            return
        self._timer.stop()
        self._timer = None

    def _step_for(self, *, event: AgentStreamEventDAO) -> Optional[str]:
        """Return the step an event implies, or ``None`` to keep the current one."""
        presentation: SessionEventPresentationDAO = SessionEventPresentation.build(event=event)
        if presentation.spinner_status:
            return presentation.spinner_status
        if event.kind.startswith("thinking_"):
            return _THINKING_STEP
        if event.kind in _TOOL_STEP_KINDS:
            self._tool_name = event.tool_name or self._tool_name
            return f"Running {self._tool_name}"
        if event.kind == "tool_result":
            return _READING_STEP
        if event.kind.startswith("text_"):
            return _WRITING_STEP
        return None
