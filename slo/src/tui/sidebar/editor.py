"""The sidebar modal's local question editor (118.a.2 §2).

Enter asks, Shift+Enter inserts a newline. The editor only reports what the operator
typed; the owner decides whether the question is admitted, and the draft stays until
the screen is told it was accepted.
"""

from __future__ import annotations

from textual import events
from textual.message import Message
from textual.widgets import TextArea

__all__ = ["SIDEBAR_EDITOR_HINT", "SidebarEditor"]

SIDEBAR_EDITOR_HINT: str = "Enter ask · Shift+Enter newline"
"""Fixed hint painted above the local editor."""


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
