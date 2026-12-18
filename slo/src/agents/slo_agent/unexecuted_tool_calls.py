"""Detection of tool calls a model wrote as answer text instead of calling."""

import re
from typing import ClassVar, Pattern

__all__ = ["UnexecutedToolCalls"]


class UnexecutedToolCalls:
    """Finds tool calls a model wrote as answer text; such calls never run."""

    _CALL_LINE: ClassVar[Pattern[str]] = re.compile(r'^ {0,3}<invoke name="[^"\n]*">\s*$')
    _FENCE_LINE: ClassVar[Pattern[str]] = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")

    @classmethod
    def count(cls, *, answer_text: str) -> int:
        """Count lines that are only an ``<invoke name="...">`` tag, outside code fences.

        A fence opens with three or more backticks or tildes (up to three leading
        spaces) and closes on the same character, at least as long, with nothing
        after it. An unclosed fence runs to the end of the text.

        Args:
            answer_text: The stored answer text.

        Returns:
            Number of tool calls written as text.
        """
        found: int = 0
        open_fence: str | None = None
        for line in answer_text.splitlines():
            fence: re.Match[str] | None = cls._FENCE_LINE.match(line)
            if open_fence is not None:
                if cls._closes(fence=fence, open_fence=open_fence):
                    open_fence = None
                continue
            if fence is not None and cls._opens(fence=fence):
                open_fence = fence.group(1)
                continue
            if cls._CALL_LINE.match(line):
                found += 1
        return found

    @classmethod
    def warning(cls, *, count: int) -> str:
        """Return the line shown below an answer that holds ``count`` written tool calls."""
        if count == 1:
            return (
                "⚠ 1 tool call in this answer was written as text. "
                "It never ran, so treat any result in it as invented."
            )
        return (
            f"⚠ {count} tool calls in this answer were written as text. "
            "None of them ran, so treat any results in it as invented."
        )

    @staticmethod
    def _opens(*, fence: re.Match[str]) -> bool:
        """A backtick fence's info string may not contain a backtick."""
        return not (fence.group(1)[0] == "`" and "`" in fence.group(2))

    @staticmethod
    def _closes(*, fence: re.Match[str] | None, open_fence: str) -> bool:
        """Return True when ``fence`` closes ``open_fence``."""
        if fence is None or fence.group(2).strip():
            return False
        marker: str = fence.group(1)
        return marker[0] == open_fence[0] and len(marker) >= len(open_fence)
