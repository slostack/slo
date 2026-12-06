"""Display one compiled Markdown result as natively selectable Textual content."""

from __future__ import annotations

from typing import Optional

from textual.content import Content, Span
from textual.selection import Selection
from textual.widgets import Static

from src.tui.widgets.markdown_content_compiler import MarkdownContentDAO, _resolve_semantic_spans

__all__ = ["CompiledMarkdownBody"]


class CompiledMarkdownBody(Static):
    """Body that paints one compiled Markdown result and serves its visible text to selection.

    WHAT: Holds the displayed ``MarkdownContentDAO``, resolves its semantic role spans through the
    active theme once mounted, and updates one ``Content`` visual. ``Content`` supplies truthful
    per-cell offsets and native selection paint without an offset mapper. It never compiles and
    never changes ``display``; display policy belongs to each subclass or block.
    WHO: ``AssistantAnswerBody`` subclasses it (and, from 116.a.2, ``AssistantThinkingBody``);
    ``Screen.get_selected_text`` queries it after a mouse selection.
    WHEN: Updated at every render boundary of its owning block.
    """

    def __init__(self, *, classes: Optional[str] = None) -> None:
        """Initialise an empty body.

        Args:
            classes (Optional[str]): Space-separated CSS classes. Defaults to None.
        """
        super().__init__(content="", classes=classes)
        self._compilation: MarkdownContentDAO = MarkdownContentDAO(raw_markdown="", visible_text="", spans=())
        self._raw_markdown: str = ""
        self._visible_text: str = ""

    @property
    def raw_markdown(self) -> str:
        """Return the raw Markdown of the displayed compilation."""
        return self._raw_markdown

    @property
    def visible_text(self) -> str:
        """Return the visible text of the displayed compilation."""
        return self._visible_text

    def show_compilation(self, *, compilation: MarkdownContentDAO) -> None:
        """Display one compiled result.

        WHAT: Stores the compilation, then paints its visible text with theme-resolved spans, or
            an empty visual when it has no visible text.
        WHO: The owning block's render paths (and ``AssistantAnswerBody.show_answer``).
        WHEN: At a render boundary, on the event loop.

        Args:
            compilation (MarkdownContentDAO): Compiled raw Markdown to display.
        """
        self._compilation = compilation
        self._raw_markdown = compilation.raw_markdown
        self._visible_text = compilation.visible_text
        if not compilation.visible_text:
            self.update("")
            return
        self.update(
            Content(text=compilation.visible_text, spans=list(self._resolved_spans(compilation=compilation)))
        )

    def is_showing_compilation(self, *, compilation: MarkdownContentDAO) -> bool:
        """Return whether this body already displays ``compilation`` (raw text, text and spans).

        Args:
            compilation (MarkdownContentDAO): Candidate compilation.

        Returns:
            bool: True when showing it again would change nothing.
        """
        return compilation == self._compilation

    def _resolved_spans(self, *, compilation: MarkdownContentDAO) -> tuple[Span, ...]:
        """Resolve semantic spans only after this body is mounted in an app."""
        if not self.is_mounted:
            return compilation.spans
        return _resolve_semantic_spans(
            spans=compilation.spans, theme_variables=self.app.current_theme.variables
        )

    def get_selection(self, selection: Selection) -> Optional[tuple[str, str]]:
        """Return the selected slice of the visible buffer.

        WHAT: Serves the visible text through Textual's documented custom-widget selection seam so
        a mouse drag over the flattened surface yields the visible text itself.
        WHO: ``Screen.get_selected_text`` calls it for every widget captured by a mouse selection.
        WHEN: After a drag selection starts, moves, or completes.

        Args:
            selection (Selection): The selected range in content coordinates.

        Returns:
            Optional[tuple[str, str]]: Extracted visible text and its line ending, or ``None`` when
                no visible text exists.
        """
        if not self._visible_text:
            return None
        return selection.extract(self._visible_text), "\n"
