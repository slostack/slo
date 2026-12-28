"""WorkflowTranscriptRenderer — shared entry-to-Rich presentation for workflow progress.

Both the external ``slo visualize`` viewer and the in-app session progress modal
render public ``TranscriptEntryDAO`` values through this one formatter, so the
two viewers cannot drift apart. It owns presentation only: no file reads, no
scrolling decisions and no execution state. Every RichLog write passes
``scroll_end=False``; the owning view decides where the reader is.

Feature 94 a.3.
"""

from __future__ import annotations

import json
from typing import Callable

from rich.text import Text
from textual.widgets import RichLog

from src.agents.slo_agent.history.transcript import TranscriptEntryDAO
from src.tui.workflows.literal_html_markdown import LiteralHtmlMarkdown

__all__ = ["WorkflowTranscriptRenderer"]

_REASONING_LIMIT: int = 2000
"""Characters of reasoning/thinking shown per entry."""

_WRITTEN_TOOL_OUTPUT_LIMIT: int = 800
"""Characters of tool output written as a RichLog block."""

_TOOL_INPUT_LIMIT: int = 800
"""Characters of tool input written under the tool header."""

_ABORTED_NOTE: str = "aborted"
"""Terminal note the replay projector gives an aborted turn."""

_SEPARATOR: str = "─" * 24
"""Dim rule closing every written entry."""


class WorkflowTranscriptRenderer:
    """Render public transcript entries for workflow progress views."""

    @classmethod
    def write_entry(cls, *, log: RichLog, entry: TranscriptEntryDAO) -> None:
        """Write one entry as header, body renderables and a closing separator.

        WHAT: Assistant answers and user messages render as Markdown, reasoning and
            thinking as italic, tool entries as a bold header plus clipped
            output. Unknown kinds fall back to their literal text.
        WHO: Called by ProgressTranscript, which the visualizer's preview and the
            session progress modal both show.
        WHEN: Once per new entry while a view paints a progress snapshot.

        Args:
            log (RichLog): Target log owned by the calling view; never scrolled here.
            entry (TranscriptEntryDAO): Public entry to render.
        """
        writer: Callable[..., None] = cls._ENTRY_WRITERS.get(entry.kind, cls._write_fallback)
        writer(log=log, entry=entry)
        log.write(Text(_SEPARATOR, style="dim"), scroll_end=False)

    @staticmethod
    def _write_user(*, log: RichLog, entry: TranscriptEntryDAO) -> None:
        """Write the user header and Markdown body.

        Args:
            log (RichLog): Target log.
            entry (TranscriptEntryDAO): User entry.
        """
        log.write(Text("▶ User", style="bold"), scroll_end=False)
        if entry.content:
            log.write(LiteralHtmlMarkdown(entry.content), scroll_end=False)

    @staticmethod
    def _write_assistant(*, log: RichLog, entry: TranscriptEntryDAO) -> None:
        """Write the assistant header, optional reasoning and Markdown answer.

        Args:
            log (RichLog): Target log.
            entry (TranscriptEntryDAO): Assistant entry.
        """
        log.write(Text("◀ Assistant", style="bold"), scroll_end=False)
        if entry.reasoning:
            log.write(Text("~ reasoning", style="bold italic"), scroll_end=False)
            log.write(
                LiteralHtmlMarkdown(entry.reasoning[:_REASONING_LIMIT], style="italic"), scroll_end=False
            )
        body: str = entry.answer or entry.content or ""
        if body:
            log.write(LiteralHtmlMarkdown(body), scroll_end=False)
        if entry.terminal_note:
            note: str = (
                "(aborted)" if entry.terminal_note == _ABORTED_NOTE else f"(error: {entry.terminal_note})"
            )
            log.write(Text(note, style="bold red"), scroll_end=False)

    @staticmethod
    def _write_thinking(*, log: RichLog, entry: TranscriptEntryDAO) -> None:
        """Write the thinking header and clipped italic Markdown body.

        Args:
            log (RichLog): Target log.
            entry (TranscriptEntryDAO): Thinking entry.
        """
        log.write(Text("~ Thinking", style="bold italic"), scroll_end=False)
        if entry.content:
            log.write(LiteralHtmlMarkdown(entry.content[:_REASONING_LIMIT], style="italic"), scroll_end=False)

    @staticmethod
    def _write_tool(*, log: RichLog, entry: TranscriptEntryDAO) -> None:
        """Write the tool header, its input and the clipped output block.

        Args:
            log (RichLog): Target log.
            entry (TranscriptEntryDAO): Tool entry.
        """
        log.write(Text(f"● {entry.tool_name or 'tool'}", style=""), scroll_end=False)
        if entry.tool_input:
            rendered_input: str = json.dumps(entry.tool_input, ensure_ascii=False, default=str)
            log.write(Text(rendered_input[:_TOOL_INPUT_LIMIT], style="dim"), scroll_end=False)
        if entry.output:
            log.write(Text(str(entry.output)[:_WRITTEN_TOOL_OUTPUT_LIMIT], style=""), scroll_end=False)

    @staticmethod
    def _write_fallback(*, log: RichLog, entry: TranscriptEntryDAO) -> None:
        """Write an entry of a kind without a dedicated layout as literal text.

        Args:
            log (RichLog): Target log.
            entry (TranscriptEntryDAO): Entry of an unlisted kind.
        """
        log.write(Text(str(entry)), scroll_end=False)

    _ENTRY_WRITERS: dict[str, Callable[..., None]] = {
        "user": _write_user,
        "assistant": _write_assistant,
        "thinking": _write_thinking,
        "tool": _write_tool,
    }
