"""The sidebar modal's local question editor (118.a.2 §2).

Enter sends (it steers a running turn), Shift+Enter inserts a newline. The editor only reports what the operator
typed; the owner decides whether the question is admitted, and the draft stays until
the screen is told it was accepted.
"""

from __future__ import annotations

from typing import Optional

from textual import events
from textual.message import Message
from textual.widgets import TextArea

from src.tui.workflows.dao import SidebarPhase

__all__ = ["SIDEBAR_IDLE_HINT", "SIDEBAR_RUNNING_HINT", "SidebarEditor", "sidebar_key_hint"]

SIDEBAR_RUNNING_HINT: str = "Enter steer · Esc stop turn"
"""What Enter and Escape do while a turn runs or stops."""

SIDEBAR_IDLE_HINT: str = "Enter ask · Esc end sidebar"
"""What Enter and Escape do while no turn runs."""

_RUNNING_PHASES: frozenset[str] = frozenset({"answering", "stopping"})


def sidebar_key_hint(*, phase: Optional[SidebarPhase]) -> str:
    """Return the key hint for the phase the sidebar is in.

    Args:
        phase (Optional[SidebarPhase]): Current live phase; ``None`` before the first one is known.

    Returns:
        str: The steer-and-stop hint while a turn runs, otherwise the ask-and-end hint.
    """
    return SIDEBAR_RUNNING_HINT if phase in _RUNNING_PHASES else SIDEBAR_IDLE_HINT


class SidebarEditor(TextArea):
    """Multiline question editor that posts ``Submitted`` on Enter and never touches the primary prompt."""

    class Submitted(Message):
        """The operator pressed Enter; the draft stays in the editor until the screen clears it."""

        def __init__(self, *, text: str) -> None:
            """Carry the full multi-line draft.

            Args:
                text (str): Draft at submission time.
            """
            super().__init__()
            self.text: str = text

    def __init__(self) -> None:
        """Build the soft-wrapping editor with a stable id."""
        super().__init__(soft_wrap=True, id="sidebar-editor")

    async def _on_key(self, event: events.Key) -> None:
        """Map Enter to submission and Shift+Enter to a newline; leave every other key to the editor.

        Args:
            event (events.Key): Native key event.
        """
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            self.post_message(self.Submitted(text=self.text))
            return
        if event.key in {"shift+enter", "meta+enter"}:
            event.prevent_default()
            event.stop()
            self.insert("\n")
            return
        await super()._on_key(event)
