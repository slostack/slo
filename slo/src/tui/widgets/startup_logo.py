"""The Slo logo shown in an empty conversation."""

from __future__ import annotations

from typing import ClassVar

from textual.content import Content
from textual.widgets import Static

from src.tui.keyboard_capability import ctrl_enter_detectable

__all__ = ["StartupLogo"]

# Traced from slo-desktop's slo-mark.svg: the heavy S, then the block cursor.
_LETTER_ROWS: tuple[str, ...] = (
    " ▗▄▟█████▙▄▖ ",
    "▐███▛▀▀▀████▌",
    "▐███▙▄▄▖▝▀▘  ",
    " ▝▜████████▙▖",
    "  ▗▄▖ ▀▀▀████",
    "▜███▙▄▄▄▄███▛",
    " ▝▀▜█████▛▀▀ ",
)
_CURSOR: str = "  " + "█" * 9
_LICENCE: str = "© 2026 Siddharth Ravichandran · GPLv2 · no warranty"


class StartupLogo(Static):
    """Show the logo and its caption until the first message.

    The caption leaves out the session, model and reasoning level: the header and the usage bar
    always show those.
    """

    NOTICE_ROWS: ClassVar[int] = 2
    """Rows always left free below the logo for warnings and command output."""

    DEFAULT_CSS: ClassVar[str] = (
        "StartupLogo { width: 100%; height: auto; text-align: center; color: $text-muted; }"
    )

    def __init__(self) -> None:
        """Start with the full logo; the transcript shortens it when the pane is small."""
        from src.cli.version import resolve_version  # noqa: PLC0415 - src.cli imports the TUI

        art: Content = Content("\n").join(
            Content.assemble((row, "#ecedef"), (_CURSOR, "#ffe36e")) for row in _LETTER_ROWS
        )
        tips: list[str] = ["/help for commands"]
        if not ctrl_enter_detectable():
            tips.append("Alt+Enter to send into a running turn")
        self._caption: Content = Content("\n").join(
            [
                Content.styled(f"Slo {resolve_version()}", "bold $text"),
                Content(" · ".join(tips)),
                Content.styled(_LICENCE, "$text-dim"),
            ]
        )
        self._full: Content = Content("\n").join([art, Content(""), self._caption])
        self._is_full: bool = True
        super().__init__(self._full, id="startup-logo")

    def fit(self, *, width: int, height: int) -> int:
        """Leave out the art when the pane is too short for it.

        Args:
            width (int): Columns available.
            height (int): Rows available, shared with any notices below.

        Returns:
            int: Rows the logo now needs.
        """
        full_rows: int = self._full.get_height({}, width)
        is_full: bool = height >= full_rows + self.NOTICE_ROWS
        if is_full != self._is_full:
            self._is_full = is_full
            self.update(self._full if is_full else self._caption)
        return full_rows if is_full else self._caption.get_height({}, width)
