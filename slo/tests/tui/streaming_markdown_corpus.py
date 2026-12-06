"""Shared corpus and recording compiler for incremental Markdown compilation tests (spec 116).

WHAT: Named tricky Markdown documents, random-document building blocks, a fixed multi-block stream
    unit, a canonical span-order helper and a recording ``StreamingMarkdownCompiler``.
WHO: ``test_streaming_markdown_compiler.py``, the answer block tests (116.a.1) and the thinking block
    tests (116.a.2).
WHEN: Imported by tests only; nothing here is used in production.
"""

from __future__ import annotations

from collections.abc import Iterator

from src.tui.widgets.markdown_content_compiler import (
    MarkdownContentDAO,
    MarkdownStreamFrameDAO,
    StreamingMarkdownCompiler,
)

__all__ = [
    "EQUIVALENCE_CORPUS",
    "RANDOM_FRAGMENTS",
    "RANDOM_SEPARATORS",
    "REFERENCE_EXCEPTION_CORPUS",
    "STREAM_DELTA_SIZE",
    "STREAM_UNIT",
    "RecordingStreamingMarkdownCompiler",
    "canonical_content",
    "stream_prefixes",
]

EQUIVALENCE_CORPUS: dict[str, str] = {
    "paragraphs": "First para with **bold**.\n\nSecond para `code`.\n\nThird.\n",
    "heading_revoke": "para one\n#x not heading\n\n# Real heading\n\nafter\n",
    "setext": "Title\n-----\n\nBody text\nTitle two\n===\n\nend\n",
    "fence_info_backtick": "intro\n```py`x\nstill para\n\n```python\ndef f():\n    return 1\n```\n\nafter fence\n",
    "unclosed_fence": "intro\n\n```python\nx = 1\n\ny = 2\n",
    "hr_revoke": "para\n***x\n\n***\n\nafter\n",
    "lists": "1. one\n2. two\n\n   continued\n3. three\n\nbetween\n\n4. four\n5. five\n\n- a\n  - nested\n- b\n\n* other bullet\n",
    "list_interrupt": "para\n- item\n- item2\n\npara2\n2. not list\n\npara3\n1. list\n",
    "table": "intro\n\n| a | b |\n|---|:-:|\n| 1 | **2** |\n| 3 | 4 |\n\nafter table\n",
    "table_interrupt": "para\nx | y\n-|-\n1 | 2\n\nend\n",
    "quote": "> quoted **x**\nlazy line\n\n> second\n> > nested\n\nout\n",
    "html": "<div>\nblock\n</div>\n\npara <b>x</b>\n\n<pre>\n\nkeep\n</pre>\n\nend\n",
    "indented_code": "para\n\n    code line\n    more\n\nafter\n",
    "diff_then_para": "```diff\n--- a\n+++ b\n@@ -1 +1 @@\n-old\n+new\n```\n\ntext after\n",
    "code_trailing_blank": "```\ncode\n\n\n```\n\nnext para\n",
    "blank_fence_then_list": "x | y\n\n\n```py\n\n\n```\n3) x\n",
    "ref_backward": "[g]: https://e.test\n\nIntro.\n\nUse [g] here.\n\nAgain [g].\n",
    "linkify": "Visit https://example.com today.\n\nAnd www.test.org too.\n",
    "emph_unclosed": "**impor tant** words\n\n*open emphasis\n\nnext\n",
    "nested_mix": "- item\n\n  > quote in item\n\n  ```\n  code in item\n  ```\n- item2\n\n# H\n\n1) paren list\n2) two\n",
    "entities": "&amp; &copy; text\n\n&nbsp;\n",
    "crlf": "a\r\n\r\nb\r\n",
}
"""Named documents whose every streamed prefix must match a full compile (spec 116.a.1 §7)."""

REFERENCE_EXCEPTION_CORPUS: dict[str, str] = {
    "ref_forward": "See [guide][g] now.\n\nMore text.\n\n[g]: https://e.test\n\nAnd [g] again.\n",
}
"""Forward-reference documents: the one known streaming exception, repaired at completed truth."""

STREAM_UNIT: str = (
    "# Unit\n\n"
    "This is a paragraph with **bold** words and `inline code` for incremental rendering "
    "and a stable, bounded live tail xyz123456789012.\n\n"
    "- first item\n- second item\n\n"
    "```python\nvalue = 1\nprint(value)\n```\n\n"
)
"""A 208-character multi-block unit (heading, paragraph, two-item list, Python fence)."""

STREAM_DELTA_SIZE: int = 13
"""Delta size that divides ``len(STREAM_UNIT)`` exactly."""

RANDOM_FRAGMENTS: tuple[str, ...] = (
    "para **b** `c`", "#", "# H1", "#x", "Title", "---", "===", "***", "***x", "- - -", "- a", "-", "* b",
    "1. one", "2. two", "3) x", "  - nested", "   cont", "> q", "> > qq", "```", "```py", "```py`", "~~~",
    "    code", "| a | b |", "|---|---|", "-|-", "x | y", "| 1 | 2 |", "<div>", "</div>", "<!--", "-->",
    "<pre>", "</pre>", "<div", "text https://e.test", "a  ", "b\\", "~~s~~", "![img](u)", "[l](u)", "*em",
    "**st", "```diff", "+add", "-rem", "@@ h @@", "&amp;", "    ", "",
)  # fmt: skip
"""Building blocks for seeded random documents; reference definitions are deliberately absent."""

RANDOM_SEPARATORS: tuple[str, ...] = ("\n", "\n", "\n\n", "\n\n\n")
"""Separators placed between random fragments."""


def stream_prefixes(*, source: str, delta_sizes: Iterator[int]) -> Iterator[str]:
    """Yield the growing prefixes of ``source`` produced by consecutive deltas.

    Args:
        source (str): Whole document to stream.
        delta_sizes (Iterator[int]): Size of each next delta; must yield positive integers.

    Yields:
        str: Each prefix after one more delta, ending with ``source`` itself.
    """
    offset: int = 0
    while offset < len(source):
        offset = min(len(source), offset + next(delta_sizes))
        yield source[:offset]


def canonical_content(*, content: MarkdownContentDAO) -> MarkdownContentDAO:
    """Return a copy whose spans are stably sorted by ``(start, longest first)``.

    WHAT: Normalises span order so incremental and full compiles can be compared while the per-inline
        sort stays in production (decision 4, deferred).
    WHO: Every "matches a full compile" check on incremental frames.

    Args:
        content (MarkdownContentDAO): Compiler output to normalise.

    Returns:
        MarkdownContentDAO: Same raw and visible text with canonically ordered spans.
    """
    return MarkdownContentDAO(
        raw_markdown=content.raw_markdown,
        visible_text=content.visible_text,
        spans=tuple(sorted(content.spans, key=lambda span: (span.start, span.start - span.end))),
    )


class RecordingStreamingMarkdownCompiler(StreamingMarkdownCompiler):
    """Real streaming compiler that keeps every frame it returns.

    WHAT: Forwards to ``StreamingMarkdownCompiler`` unchanged and appends each returned frame.
    WHO: Block tests inject it through the production ``markdown_compiler=`` keyword.
    WHEN: For the lifetime of one block under test.
    """

    def __init__(self) -> None:
        """Start with empty frame records."""
        super().__init__()
        self.update_frames: list[MarkdownStreamFrameDAO] = []
        self.final_frames: list[MarkdownStreamFrameDAO] = []

    def compile_update(self, *, raw_markdown: str) -> MarkdownStreamFrameDAO:
        """Compile a streaming update and record its frame.

        Args:
            raw_markdown (str): Whole current raw text.

        Returns:
            MarkdownStreamFrameDAO: The real compiler's frame.
        """
        frame: MarkdownStreamFrameDAO = super().compile_update(raw_markdown=raw_markdown)
        self.update_frames.append(frame)
        return frame

    def compile_final(self, *, raw_markdown: str) -> MarkdownStreamFrameDAO:
        """Compile completed truth and record its frame.

        Args:
            raw_markdown (str): Whole completed raw text.

        Returns:
            MarkdownStreamFrameDAO: The real compiler's frame.
        """
        frame: MarkdownStreamFrameDAO = super().compile_final(raw_markdown=raw_markdown)
        self.final_frames.append(frame)
        return frame
