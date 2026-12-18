"""LiteralHtmlMarkdown — Rich Markdown that shows HTML-looking text instead of dropping it.

Rich's ``Markdown`` treats ``<invoke name="bash">`` as raw HTML and paints nothing, so a
model answer that mentions such tags looks blank. This subclass rewrites the parsed tokens
before rendering: an HTML block becomes a code block and inline HTML becomes plain text.
Headings, lists and inline code are untouched.
"""

from __future__ import annotations

from collections.abc import Iterable

from markdown_it.token import Token
from rich.markdown import Markdown

__all__ = ["LiteralHtmlMarkdown"]


class LiteralHtmlMarkdown(Markdown):
    """Markdown whose HTML blocks and inline HTML are painted literally."""

    def __init__(self, markup: str, **options: object) -> None:
        """Parse ``markup`` and make every HTML token literal.

        Args:
            markup (str): Markdown source, possibly containing HTML-looking text.
            **options (object): Any option Rich's ``Markdown`` accepts.
        """
        super().__init__(markup, **options)  # type: ignore[arg-type]
        self._make_literal(tokens=self.parsed)

    @classmethod
    def _make_literal(cls, *, tokens: Iterable[Token]) -> None:
        """Rewrite HTML tokens, and their children, as code blocks or text."""
        for token in tokens:
            if token.type == "html_block":
                token.type = "fence"
                token.tag = "code"
                token.info = ""
            elif token.type == "html_inline":
                token.type = "text"
            if token.children:
                cls._make_literal(tokens=token.children)
