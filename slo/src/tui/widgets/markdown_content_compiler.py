"""Compile Markdown ASTs into readable, natively selectable Textual content."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Optional

from markdown_it import MarkdownIt
from markdown_it.token import Token as MarkdownToken
from pygments import lex
from pygments.lexer import Lexer
from pygments.lexers import get_lexer_by_name
from pygments.token import Comment, Keyword, Literal, Name, Number, String, Token
from textual._cells import cell_len
from textual.content import Span
from textual.style import Style

__all__ = [
    "MarkdownContentCompiler",
    "MarkdownContentDAO",
    "MarkdownStreamFrameDAO",
    "StreamingMarkdownCompiler",
]

_LOGGER = logging.getLogger(__name__)
_SUPPORTED_LEXER_ALIASES: dict[str, str] = {
    "python": "python",
    "py": "python",
    "go": "go",
    "golang": "go",
    "c": "c",
    "c++": "cpp",
    "c#": "csharp",
    "java": "java",
    "rust": "rust",
    "zig": "zig",
    "bash": "bash",
    "sh": "bash",
    "shell": "bash",
    "json": "json",
    "yaml": "yaml",
    "yml": "yaml",
    "diff": "diff",
    "patch": "diff",
    "javascript": "javascript",
    "js": "javascript",
    "typescript": "typescript",
    "ts": "typescript",
    "tsx": "tsx",
    "jsx": "jsx",
    "toml": "toml",
    "ini": "ini",
    "xml": "xml",
    "html": "html",
    "css": "css",
    "sql": "sql",
    "dockerfile": "dockerfile",
    "markdown": "markdown",
    "md": "markdown",
}
_DIFF_LEXER_NAMES: frozenset[str] = frozenset({"diff", "patch"})


@dataclass(frozen=True)
class MarkdownContentDAO:
    """Hold exact raw Markdown and its independently selectable visible buffer.

    Attributes:
        raw_markdown (str): Exact compiled source.
        visible_text (str): Selectable text with terminal newlines trimmed.
        spans (tuple[Span, ...]): Semantic role spans over ``visible_text``.
    """

    raw_markdown: str
    visible_text: str
    spans: tuple[Span, ...]

    def has_valid_spans(self) -> bool:
        """Return whether every span lies within ``visible_text`` (0 <= start <= end <= len).

        WHAT: Owns the span-bounds invariant that output must satisfy before reaching Textual.
        WHO: ``_VisibleBufferWriter.build`` and ``StreamingMarkdownCompiler`` after a join.
        WHEN: Once per compiled result, before it is returned.

        Returns:
            bool: True when every span is inside the visible text.
        """
        visible_length: int = len(self.visible_text)
        return all(0 <= span.start <= span.end <= visible_length for span in self.spans)


@dataclass(frozen=True)
class MarkdownStreamFrameDAO:
    """One streaming compile result plus the evidence of the work it took.

    Attributes:
        content (MarkdownContentDAO): The result for this render boundary.
        compiled_characters (int): Raw characters passed to the parser in this call, summed over every
            parse; a fallback full compile counts ``len(raw_markdown)``; ``0`` when a cached full
            compile is reused.
        frozen_characters (int): Length of the frozen raw prefix after the call.
        is_full_compile (bool): True iff no frozen part contributed to ``content``.
    """

    content: MarkdownContentDAO
    compiled_characters: int
    frozen_characters: int
    is_full_compile: bool


@dataclass(frozen=True)
class _FrozenMarkdownPartDAO:
    """Finished top-level blocks of a streaming document, compiled once.

    Attributes:
        raw_markdown (str): Source prefix of finished blocks; ends exactly at a settled block start.
        visible_text (str): Untrimmed compiled text of that prefix.
        spans (tuple[Span, ...]): Spans over ``visible_text``, each chunk in its writer's order.
        references (Mapping[str, Mapping[str, object]]): markdown-it reference definitions of the
            prefix, read-only and detached at both mapping levels.
    """

    raw_markdown: str
    visible_text: str
    spans: tuple[Span, ...]
    references: Mapping[str, Mapping[str, object]]


@dataclass(frozen=True)
class _BlockStartDAO:
    """Where one top-level block starts in a compiled part's source.

    Attributes:
        line (int): ``token.map[0]``, relative to the part's source.
        is_table (bool): Whether the block is a table, which also needs its delimiter row settled.
    """

    line: int
    is_table: bool


@dataclass(frozen=True)
class _CompiledMarkdownPartDAO:
    """One untrimmed stretch of a document compiled as a continuation.

    Attributes:
        visible_text (str): Untrimmed text emitted by this part's writer (preceding text excluded).
        spans (tuple[Span, ...]): The writer's spans in its order, relative to this part's offset 0.
        references (Mapping[str, Mapping[str, object]]): Carried plus newly defined references,
            detached at both mapping levels.
        block_starts (tuple[_BlockStartDAO, ...]): Top-level block starts in source order.
    """

    visible_text: str
    spans: tuple[Span, ...]
    references: Mapping[str, Mapping[str, object]]
    block_starts: tuple[_BlockStartDAO, ...]


_EMPTY_FROZEN_PART: _FrozenMarkdownPartDAO = _FrozenMarkdownPartDAO(
    raw_markdown="", visible_text="", spans=(), references=MappingProxyType({})
)


class _VisibleBufferWriter:
    """Own the compiler's sole append-only visible text buffer and role spans."""

    def __init__(self, *, preceding_text: str = "") -> None:
        """Start an empty buffer, optionally continuing an earlier part of the same document.

        Args:
            preceding_text (str): Visible text an earlier part already emitted. Only its last two
                characters are kept; it is never emitted. Defaults to "" (a new document).
        """
        self._parts: list[str] = []
        self._spans: list[Span] = []
        self._length: int = 0
        self._tail: str = preceding_text[-2:]
        self._continues_text: bool = bool(preceding_text)

    def append_text(self, *, text: str) -> tuple[int, int]:
        """Append text and return its half-open visible range."""
        start: int = self._length
        self._parts.append(text)
        self._length += len(text)
        self._tail = (self._tail + text)[-2:]
        return start, self._length

    def append_styled_text(self, *, text: str, role: str) -> tuple[int, int]:
        """Append text and assign a semantic role to its non-empty range."""
        start, end = self.append_text(text=text)
        self.add_span(start=start, end=end, role=role)
        return start, end

    def append_prefix(self, *, text: str, role: str) -> tuple[int, int]:
        """Append compiler-owned structural text with its semantic role."""
        return self.append_styled_text(text=text, role=role)

    def _has_document_text(self) -> bool:
        """Return whether this buffer or an earlier part of the document emitted text."""
        return self._length > 0 or self._continues_text

    def append_newline_if_needed(self) -> None:
        """Terminate a non-empty current line exactly once."""
        if self._has_document_text() and not self._tail.endswith("\n"):
            self.append_text(text="\n")

    def append_block_separator_if_needed(self) -> None:
        """Separate non-empty adjacent blocks with exactly one blank line."""
        if not self._has_document_text():
            return
        if self._tail.endswith("\n\n"):
            return
        if self._tail.endswith("\n"):
            self.append_text(text="\n")
        else:
            self.append_text(text="\n\n")

    def add_span(self, *, start: int, end: int, role: str) -> None:
        """Add a bounded non-empty semantic role span."""
        if start < end:
            self._spans.append(Span(start, end, role))

    @property
    def length(self) -> int:
        """Return the current visible length."""
        return self._length

    @property
    def visible_text(self) -> str:
        """Return the visible text written so far."""
        return "".join(self._parts)

    def trim_terminal_newlines(self) -> None:
        """Discard compiler-created terminal line separators before building output."""
        text: str = self.visible_text
        trimmed_text: str = text.rstrip("\n")
        if trimmed_text == text:
            return
        self._parts = [trimmed_text]
        self._length = len(trimmed_text)
        self._tail = trimmed_text[-2:]
        self._spans = [span for span in self._spans if span.end <= self._length]

    def build(self, *, raw_markdown: str) -> MarkdownContentDAO:
        """Build validated immutable output or use a safe literal fallback."""
        content: MarkdownContentDAO = MarkdownContentDAO(
            raw_markdown=raw_markdown, visible_text=self.visible_text, spans=tuple(self._spans)
        )
        if not content.has_valid_spans():
            _LOGGER.warning("markdown_compilation_invariant_failed", extra={"raw_length": len(raw_markdown)})
            return _plain_visible_fallback(raw_markdown=raw_markdown)
        return content


class MarkdownContentCompiler:
    """Compile markdown-it AST tokens into one readable visible text buffer."""

    @classmethod
    def compile(cls, *, raw_markdown: str) -> MarkdownContentDAO:
        """Compile raw Markdown into visible text and semantic role spans.

        Args:
            raw_markdown (str): Exact message source retained by its owner.

        Returns:
            MarkdownContentDAO: Raw source, selectable visible text, and visible-buffer spans.
        """
        if not raw_markdown or raw_markdown.isspace():
            return _plain_visible_fallback(raw_markdown=raw_markdown)
        try:
            tokens: list[MarkdownToken] = MarkdownIt("gfm-like").parse(raw_markdown)
            writer = _VisibleBufferWriter()
            _BlockCompiler(tokens=tokens, writer=writer).compile()
            return writer.build(raw_markdown=raw_markdown)
        except Exception as error:
            _LOGGER.warning(
                "markdown_compilation_failed",
                extra={"exception_type": type(error).__name__, "raw_length": len(raw_markdown)},
            )
            return _plain_visible_fallback(raw_markdown=raw_markdown)


class StreamingMarkdownCompiler:
    """Compile one growing Markdown message, re-compiling only its unfinished tail.

    WHAT: Keeps finished top-level blocks compiled (the frozen part) and compiles the live
    part as a continuation, so each result equals a full compile. The one exception is a reference
    definition that arrives after a block using it was frozen; ``compile_final`` repairs it.
    WHO: One instance per streaming body, owned by AssistantStreamBlock (and, from 116.a.2,
    AssistantStreamThinkingBlock).
    WHEN: compile_update on every streaming flush; compile_final at completed truth. All calls run
    synchronously on the Textual event loop; the instance holds no locks, threads or I/O.
    """

    def __init__(self) -> None:
        """Start with no frozen part and no cached full compile."""
        self._frozen_part: _FrozenMarkdownPartDAO = _EMPTY_FROZEN_PART
        self._full_compile: Optional[MarkdownContentDAO] = None

    def compile_update(self, *, raw_markdown: str) -> MarkdownStreamFrameDAO:
        """Compile the whole current text of a streaming message, reusing its frozen blocks.

        WHAT: Compiles only the text after the frozen part, freezes newly settled blocks, and joins
            the parts. Unstreamable text (empty, whitespace-only or containing ``\\r``), a rewritten
            prefix, an exception or an invalid join falls back to a whole compile.
        WHO: The owning block's flush while the message is streaming.
        WHEN: On every streaming render boundary.

        Args:
            raw_markdown (str): Whole current raw text; any string.

        Returns:
            MarkdownStreamFrameDAO: Content matching a full compile (except a frozen forward
                reference) and the work it took. Never raises.
        """
        if not raw_markdown or raw_markdown.isspace() or "\r" in raw_markdown:
            return self._compile_whole(raw_markdown=raw_markdown)
        self._discard_state_for_other_text(raw_markdown=raw_markdown)
        try:
            return self._compile_incrementally(raw_markdown=raw_markdown)
        except Exception as error:
            _LOGGER.warning(
                "streaming_markdown_compilation_failed",
                extra={"exception_type": type(error).__name__, "raw_length": len(raw_markdown)},
            )
            return self._compile_whole(raw_markdown=raw_markdown)

    def compile_final(self, *, raw_markdown: str) -> MarkdownStreamFrameDAO:
        """Return the full compile of completed text, compiling it at most once.

        WHAT: Reuses a cached full compile of the same raw text, otherwise compiles it whole and
            drops the frozen part.
        WHO: The owning block at completed truth (finalize, seal, abort, failure).
        WHEN: Once per completed-truth render; repeated calls for identical text reuse the cache.

        Args:
            raw_markdown (str): Whole completed raw text.

        Returns:
            MarkdownStreamFrameDAO: A frame whose content equals ``MarkdownContentCompiler.compile``.
        """
        if self._full_compile is not None and self._full_compile.raw_markdown == raw_markdown:
            return MarkdownStreamFrameDAO(
                content=self._full_compile, compiled_characters=0, frozen_characters=0, is_full_compile=True
            )
        return self._compile_whole(raw_markdown=raw_markdown)

    def _discard_state_for_other_text(self, *, raw_markdown: str) -> None:
        """Drop a frozen part the text no longer starts with and a cache of different text."""
        if not raw_markdown.startswith(self._frozen_part.raw_markdown):
            self._frozen_part = _EMPTY_FROZEN_PART
        if self._full_compile is not None and self._full_compile.raw_markdown != raw_markdown:
            self._full_compile = None

    def _compile_incrementally(self, *, raw_markdown: str) -> MarkdownStreamFrameDAO:
        """Compile the live tail, freeze its settled blocks once, and join it to the frozen part.

        Raises:
            ValueError: When the joined content breaks the span-bounds invariant.
        """
        live_markdown: str = raw_markdown[len(self._frozen_part.raw_markdown) :]
        live_part: _CompiledMarkdownPartDAO = self._compile_part(markdown=live_markdown)
        compiled_characters: int = len(live_markdown)
        freeze_offset: int = self._settled_freeze_offset(
            markdown=live_markdown, block_starts=live_part.block_starts
        )
        if freeze_offset > 0:
            self._freeze(markdown=live_markdown[:freeze_offset])
            live_markdown = live_markdown[freeze_offset:]
            live_part = self._compile_part(markdown=live_markdown)
            compiled_characters += freeze_offset + len(live_markdown)
        content: MarkdownContentDAO = self._joined_content(raw_markdown=raw_markdown, live_part=live_part)
        if not content.has_valid_spans():
            raise ValueError("markdown_compilation_invariant_failed")
        is_full_compile: bool = not self._frozen_part.raw_markdown
        self._full_compile = content if is_full_compile else None
        return MarkdownStreamFrameDAO(
            content=content,
            compiled_characters=compiled_characters,
            frozen_characters=len(self._frozen_part.raw_markdown),
            is_full_compile=is_full_compile,
        )

    def _compile_whole(self, *, raw_markdown: str) -> MarkdownStreamFrameDAO:
        """Compile the whole text with the pure compiler, dropping the frozen part and caching it."""
        self._frozen_part = _EMPTY_FROZEN_PART
        self._full_compile = MarkdownContentCompiler.compile(raw_markdown=raw_markdown)
        return MarkdownStreamFrameDAO(
            content=self._full_compile,
            compiled_characters=len(raw_markdown),
            frozen_characters=0,
            is_full_compile=True,
        )

    def _compile_part(self, *, markdown: str) -> _CompiledMarkdownPartDAO:
        """Compile one stretch after the frozen part as a continuation, untrimmed.

        Raises:
            TypeError: When markdown-it returns a malformed reference registry.
        """
        environment: dict[str, object] = {
            "references": {label: dict(entry) for label, entry in self._frozen_part.references.items()}
        }
        tokens: list[MarkdownToken] = MarkdownIt("gfm-like").parse(markdown, env=environment)
        writer: _VisibleBufferWriter = _VisibleBufferWriter(
            preceding_text=self._frozen_part.visible_text[-2:]
        )
        _BlockCompiler(tokens=tokens, writer=writer).compile_part(
            follows_earlier_blocks=bool(self._frozen_part.raw_markdown)
        )
        return _CompiledMarkdownPartDAO(
            visible_text=writer.visible_text,
            spans=tuple(writer._spans),
            references=_detached_references(references=environment.get("references")),
            block_starts=_top_level_block_starts(tokens=tokens),
        )

    def _freeze(self, *, markdown: str) -> None:
        """Compile newly settled blocks once and append them to the frozen part."""
        part: _CompiledMarkdownPartDAO = self._compile_part(markdown=markdown)
        frozen_part: _FrozenMarkdownPartDAO = self._frozen_part
        self._frozen_part = _FrozenMarkdownPartDAO(
            raw_markdown=frozen_part.raw_markdown + markdown,
            visible_text=frozen_part.visible_text + part.visible_text,
            spans=frozen_part.spans + _shifted_spans(spans=part.spans, offset=len(frozen_part.visible_text)),
            references=part.references,
        )

    def _joined_content(
        self, *, raw_markdown: str, live_part: _CompiledMarkdownPartDAO
    ) -> MarkdownContentDAO:
        """Join frozen and live text, trim terminal newlines once, and drop spans past the end."""
        offset: int = len(self._frozen_part.visible_text)
        trimmed_text: str = (self._frozen_part.visible_text + live_part.visible_text).rstrip("\n")
        live_spans: tuple[Span, ...] = _shifted_spans(spans=live_part.spans, offset=offset)
        return MarkdownContentDAO(
            raw_markdown=raw_markdown,
            visible_text=trimmed_text,
            spans=tuple(
                span for span in self._frozen_part.spans + live_spans if span.end <= len(trimmed_text)
            ),
        )

    @staticmethod
    def _settled_freeze_offset(*, markdown: str, block_starts: tuple[_BlockStartDAO, ...]) -> int:
        """Return the raw offset of the last settled top-level block start after the first, or 0.

        A block start is settled when its first source line ends with a newline; a table start
        also needs its delimiter row (the next line) to end with one. Unsettled starts can still be
        revoked by later text on the same line (``para\\n#`` becoming ``para\\n#x``).
        """
        line_offsets: list[int] = [
            0,
            *(index + 1 for index, character in enumerate(markdown) if character == "\n"),
        ]
        complete_line_count: int = len(line_offsets) - 1
        freeze_offset: int = 0
        for block_start in block_starts[1:]:
            settled_line_count: int = block_start.line + (2 if block_start.is_table else 1)
            if complete_line_count < settled_line_count:
                break
            freeze_offset = line_offsets[block_start.line]
        return freeze_offset


def _top_level_block_starts(*, tokens: list[MarkdownToken]) -> tuple[_BlockStartDAO, ...]:
    """Return the start line of every top-level block token, in source order."""
    return tuple(
        _BlockStartDAO(line=token.map[0], is_table=token.type == "table_open")
        for token in tokens
        if token.level == 0 and token.nesting != -1 and token.map is not None
    )


def _detached_references(*, references: object) -> Mapping[str, Mapping[str, object]]:
    """Validate markdown-it's reference registry and copy it into read-only mappings.

    Raises:
        TypeError: When the registry is not a mapping of string labels to mapping entries.
    """
    if not isinstance(references, Mapping):
        raise TypeError("markdown_references_not_a_mapping")
    detached: dict[str, Mapping[str, object]] = {}
    for label, entry in references.items():
        if not isinstance(label, str) or not isinstance(entry, Mapping):
            raise TypeError("markdown_reference_entry_malformed")
        detached[label] = MappingProxyType(dict(entry))
    return MappingProxyType(detached)


def _shifted_spans(*, spans: tuple[Span, ...], offset: int) -> tuple[Span, ...]:
    """Return ``spans`` moved right by ``offset`` visible characters."""
    return tuple(Span(span.start + offset, span.end + offset, span.style) for span in spans)


@dataclass(frozen=True)
class _ListLineContext:
    """Describe a list line without deriving depth from its rendered marker."""

    depth: int
    marker: Optional[str] = None

    @property
    def indentation(self) -> str:
        """Return the exact two-space indentation for this AST list depth."""
        return "  " * self.depth


class _BlockCompiler:
    """Walk block tokens and delegate all visible writes to one writer."""

    def __init__(self, *, tokens: list[MarkdownToken], writer: _VisibleBufferWriter) -> None:
        """Store one token sequence and its shared writer."""
        self._tokens = tokens
        self._writer = writer
        self._index: int = 0

    def compile(self) -> None:
        """Compile every top-level block without a leading or trailing separator."""
        self._compile_until(close_type=None, quote_depth=0, list_line_context=None)
        self._trim_terminal_newlines()

    def compile_part(self, *, follows_earlier_blocks: bool) -> None:
        """Compile every top-level block of one document part without trimming.

        WHAT: Writes this part exactly as a full compile would write it after earlier blocks.
        WHO: StreamingMarkdownCompiler._compile_part.
        WHEN: Once per live or newly frozen part on each streaming update.

        Args:
            follows_earlier_blocks (bool): Whether earlier top-level blocks precede this part, so
                its first block is separated from them as in a full compile.
        """
        self._compile_until(
            close_type=None,
            quote_depth=0,
            list_line_context=None,
            first_block=not follows_earlier_blocks,
        )

    def _compile_until(
        self,
        *,
        close_type: Optional[str],
        quote_depth: int,
        list_line_context: Optional[_ListLineContext],
        first_block: bool = True,
    ) -> None:
        """Compile tokens until a matching container close token is reached.

        Args:
            close_type (Optional[str]): Container close token type, or None for top level.
            quote_depth (int): Current blockquote nesting depth.
            list_line_context (Optional[_ListLineContext]): List prefix for the next line, if any.
            first_block (bool): Whether the next block is the first one, so no separator precedes
                it. Defaults to True; a top-level continuation passes False.
        """
        while self._index < len(self._tokens):
            token = self._tokens[self._index]
            token_type: str = getattr(token, "type", "")
            if close_type is not None and token_type == close_type:
                self._index += 1
                return
            if token_type in {"paragraph_open", "heading_open", "fence", "code_block", "hr", "html_block"}:
                if not first_block:
                    self._append_container_separator(
                        quote_depth=quote_depth, list_line_context=list_line_context
                    )
                self._compile_leaf_block(
                    token=token,
                    quote_depth=quote_depth,
                    list_line_context=list_line_context,
                )
                first_block = False
                list_line_context = None
                continue
            if token_type == "table_open":
                if not first_block:
                    self._append_container_separator(
                        quote_depth=quote_depth, list_line_context=list_line_context
                    )
                self._compile_table(quote_depth=quote_depth, list_line_context=list_line_context)
                first_block = False
                list_line_context = None
                continue
            if token_type == "blockquote_open":
                if not first_block:
                    self._append_container_separator(
                        quote_depth=quote_depth, list_line_context=list_line_context
                    )
                self._index += 1
                self._compile_until(
                    close_type="blockquote_close",
                    quote_depth=quote_depth + 1,
                    list_line_context=list_line_context,
                )
                first_block = False
                list_line_context = None
                continue
            if token_type in {"bullet_list_open", "ordered_list_open"}:
                if not first_block:
                    self._append_container_separator(
                        quote_depth=quote_depth, list_line_context=list_line_context
                    )
                self._compile_list(token=token, quote_depth=quote_depth, depth=0)
                first_block = False
                list_line_context = None
                continue
            if token_type == "inline":
                self._append_line_prefix(quote_depth=quote_depth, list_line_context=list_line_context)
                _append_inline(token=token, writer=self._writer)
                self._index += 1
                first_block = False
                list_line_context = None
                continue
            content: str = getattr(token, "content", "")
            if content:
                _LOGGER.warning(
                    "markdown_compiler_unhandled_leaf",
                    extra={"token_type": token_type, "content_length": len(content)},
                )
                self._append_line_prefix(quote_depth=quote_depth, list_line_context=list_line_context)
                self._writer.append_text(text=content)
                first_block = False
                list_line_context = None
            self._index += 1

    def _append_container_separator(
        self, *, quote_depth: int, list_line_context: Optional[_ListLineContext]
    ) -> None:
        """Separate top-level blocks while keeping continuous lists and quotes line-oriented."""
        if quote_depth or list_line_context is not None:
            self._writer.append_newline_if_needed()
            return
        self._writer.append_block_separator_if_needed()

    def _compile_leaf_block(
        self, *, token: object, quote_depth: int, list_line_context: Optional[_ListLineContext]
    ) -> None:
        """Compile one paragraph, heading, code, rule, or literal HTML block."""
        token_type: str = getattr(token, "type", "")
        self._append_line_prefix(quote_depth=quote_depth, list_line_context=list_line_context)
        if token_type in {"paragraph_open", "heading_open"}:
            inline = self._tokens[self._index + 1] if self._index + 1 < len(self._tokens) else token
            start: int = self._writer.length
            _append_inline(token=inline, writer=self._writer)
            if token_type == "heading_open":
                self._writer.add_span(start=start, end=self._writer.length, role="markdown-heading")
            self._index += 3
            return
        if token_type in {"fence", "code_block"}:
            _append_code_block(token=token, writer=self._writer)
            self._index += 1
            return
        if token_type == "hr":
            self._writer.append_styled_text(text="─", role="markdown-muted")
            self._index += 1
            return
        self._writer.append_text(text=getattr(token, "content", ""))
        self._index += 1

    def _compile_table(self, *, quote_depth: int, list_line_context: Optional[_ListLineContext]) -> None:
        """Compile one markdown-it table as terminal-cell-width-aligned visible columns."""
        rows: list[list[tuple[MarkdownToken, bool]]] = self._consume_table_rows()
        column_widths: list[int] = self._table_column_widths(rows=rows)
        self._append_table_rows(
            rows=rows,
            column_widths=column_widths,
            quote_depth=quote_depth,
            list_line_context=list_line_context,
        )

    def _consume_table_rows(self) -> list[list[tuple[MarkdownToken, bool]]]:
        """Consume the current table and retain every row's inline AST cells."""
        rows: list[list[tuple[MarkdownToken, bool]]] = []
        self._index += 1
        while self._index < len(self._tokens):
            token: MarkdownToken = self._tokens[self._index]
            token_type: str = getattr(token, "type", "")
            if token_type == "table_close":
                self._index += 1
                return rows
            if token_type == "tr_open":
                cells: list[tuple[MarkdownToken, bool]] = self._consume_table_row()
                if cells:
                    rows.append(cells)
                continue
            self._index += 1
        return rows

    def _consume_table_row(self) -> list[tuple[MarkdownToken, bool]]:
        """Consume one table row and return its inline cell tokens with header metadata."""
        cells: list[tuple[MarkdownToken, bool]] = []
        self._index += 1
        while self._index < len(self._tokens):
            token: MarkdownToken = self._tokens[self._index]
            token_type: str = getattr(token, "type", "")
            if token_type == "tr_close":
                self._index += 1
                return cells
            if token_type not in {"th_open", "td_open"}:
                self._index += 1
                continue
            inline: MarkdownToken = self._tokens[self._index + 1]
            cells.append((inline, token_type == "th_open"))
            self._index += 3
        return cells

    def _table_column_widths(self, *, rows: list[list[tuple[MarkdownToken, bool]]]) -> list[int]:
        """Return the maximum terminal-cell width for each table column."""
        column_widths: list[int] = []
        for row in rows:
            for column_index, (inline, _is_header) in enumerate(row):
                visible_width: int = cell_len(self._visible_text_for_inline(token=inline))
                if column_index == len(column_widths):
                    column_widths.append(visible_width)
                    continue
                column_widths[column_index] = max(column_widths[column_index], visible_width)
        return column_widths

    def _append_table_rows(
        self,
        *,
        rows: list[list[tuple[MarkdownToken, bool]]],
        column_widths: list[int],
        quote_depth: int,
        list_line_context: Optional[_ListLineContext],
    ) -> None:
        """Append every table row with padding after each non-final visible cell."""
        for row in rows:
            self._append_table_row(
                cells=row,
                column_widths=column_widths,
                quote_depth=quote_depth,
                list_line_context=list_line_context,
            )

    def _append_table_row(
        self,
        *,
        cells: list[tuple[MarkdownToken, bool]],
        column_widths: list[int],
        quote_depth: int,
        list_line_context: Optional[_ListLineContext],
    ) -> None:
        """Append one aligned header or data row without source-only Markdown delimiters."""
        self._append_line_prefix(quote_depth=quote_depth, list_line_context=list_line_context)
        row_start: int = self._writer.length
        is_header: bool = all(cell_is_header for _inline, cell_is_header in cells)
        for column_index, (inline, _cell_is_header) in enumerate(cells):
            cell_start: int = self._writer.length
            _append_inline(token=inline, writer=self._writer)
            if column_index == len(cells) - 1:
                continue
            cell_width: int = cell_len(self._writer.visible_text[cell_start : self._writer.length])
            padding_width: int = max(column_widths[column_index] - cell_width, 0)
            self._writer.append_text(text=" " * padding_width)
            self._writer.append_styled_text(text=" · ", role="markdown-muted")
        if is_header:
            self._writer.add_span(start=row_start, end=self._writer.length, role="markdown-heading")
        self._writer.append_newline_if_needed()

    def _visible_text_for_inline(self, *, token: MarkdownToken) -> str:
        """Compile one inline cell into isolated visible text for width measurement only."""
        writer = _VisibleBufferWriter()
        _append_inline(token=token, writer=writer)
        return writer.visible_text

    def _compile_list(self, *, token: object, quote_depth: int, depth: int) -> None:
        """Compile a list using AST start metadata and compiler-owned markers."""
        ordered: bool = getattr(token, "type", "") == "ordered_list_open"
        attrs: object = getattr(token, "attrs", {}) or {}
        start_value: str | int = attrs.get("start", 1) if isinstance(attrs, dict) else 1
        ordinal: int = int(start_value) if str(start_value).isdigit() else 1
        close_type: str = "ordered_list_close" if ordered else "bullet_list_close"
        self._index += 1
        while (
            self._index < len(self._tokens) and getattr(self._tokens[self._index], "type", "") != close_type
        ):
            if getattr(self._tokens[self._index], "type", "") != "list_item_open":
                self._index += 1
                continue
            prefix: str = f"{ordinal}. " if ordered else "• "
            self._index += 1
            self._compile_list_item(quote_depth=quote_depth, depth=depth, marker=prefix)
            if (
                self._index < len(self._tokens)
                and getattr(self._tokens[self._index], "type", "") != close_type
            ):
                self._writer.append_newline_if_needed()
            ordinal += 1
        if self._index < len(self._tokens):
            self._index += 1

    def _compile_list_item(self, *, quote_depth: int, depth: int, marker: str) -> None:
        """Compile one list item and preserve nested blocks as new indented lines."""
        self._compile_list_item_content(quote_depth=quote_depth, depth=depth, marker=marker)

    def _compile_list_item_content(self, *, quote_depth: int, depth: int, marker: str) -> None:
        """Compile a list item's direct blocks and nested lists without a separator."""
        first_block: bool = True
        while self._index < len(self._tokens):
            token = self._tokens[self._index]
            token_type: str = getattr(token, "type", "")
            if token_type == "list_item_close":
                self._index += 1
                return
            if token_type in {"bullet_list_open", "ordered_list_open"}:
                self._writer.append_newline_if_needed()
                self._compile_list(token=token, quote_depth=quote_depth, depth=depth + 1)
                first_block = False
                continue
            if token_type == "blockquote_open":
                self._writer.append_newline_if_needed()
                self._index += 1
                self._compile_until(
                    close_type="blockquote_close",
                    quote_depth=quote_depth + 1,
                    list_line_context=_ListLineContext(depth=depth + 1),
                )
                first_block = False
                continue
            if token_type in {"paragraph_open", "heading_open", "fence", "code_block", "hr", "html_block"}:
                if not first_block:
                    self._writer.append_newline_if_needed()
                self._compile_leaf_block(
                    token=token,
                    quote_depth=quote_depth,
                    list_line_context=_ListLineContext(
                        depth=depth if first_block else depth + 1, marker=marker if first_block else None
                    ),
                )
                first_block = False
                continue
            self._index += 1

    def _append_line_prefix(self, *, quote_depth: int, list_line_context: Optional[_ListLineContext]) -> None:
        """Write AST-depth indentation, quote, and optional list marker before a visible line."""
        if list_line_context is not None:
            self._writer.append_text(text=list_line_context.indentation)
        if quote_depth:
            self._writer.append_prefix(text="│ " * quote_depth, role="markdown-quote")
        if list_line_context is not None and list_line_context.marker is not None:
            self._writer.append_prefix(text=list_line_context.marker.rstrip(), role="markdown-muted")
            self._writer.append_text(text=" ")

    def _trim_terminal_newlines(self) -> None:
        """Remove compiler-only terminal separators without modifying source fallback paths."""
        self._writer.trim_terminal_newlines()


def _append_inline(*, token: object, writer: _VisibleBufferWriter) -> None:
    """Append inline AST children while hiding Markdown control syntax."""
    children: list[object] = getattr(token, "children", None) or []
    stack: list[tuple[str, int, Optional[str], int]] = []
    pending_spans: list[tuple[int, int, int, str]] = []
    for child_index, child in enumerate(children):
        child_type: str = getattr(child, "type", "")
        if child_type == "text":
            writer.append_text(text=getattr(child, "content", ""))
        elif child_type in {"softbreak", "hardbreak"}:
            writer.append_text(text="\n")
        elif child_type == "code_inline":
            writer.append_styled_text(text=getattr(child, "content", ""), role="markdown-inline-code")
        elif child_type in {"em_open", "strong_open", "link_open", "s_open"}:
            role: str = {
                "em_open": "markdown-emphasis",
                "strong_open": "markdown-strong",
                "link_open": "markdown-link",
                "s_open": "markdown-emphasis",
            }[child_type]
            attrs: object = getattr(child, "attrs", {}) or {}
            href: Optional[str] = attrs.get("href") if isinstance(attrs, dict) else None
            stack.append((role, writer.length, href, child_index))
        elif child_type in {"em_close", "strong_close", "link_close", "s_close"}:
            if stack:
                role, start, _href, open_index = stack.pop()
                pending_spans.append((open_index, start, writer.length, role))
        elif child_type == "image":
            writer.append_styled_text(text=getattr(child, "content", ""), role="markdown-link")
        else:
            content: str = getattr(child, "content", "")
            if content:
                _LOGGER.warning(
                    "markdown_compiler_unhandled_leaf",
                    extra={"token_type": child_type, "content_length": len(content)},
                )
                writer.append_text(text=content)
    ordered_inline_spans: list[tuple[int, int, int, str]] = sorted(pending_spans, key=lambda span: span[0])
    writer._spans.extend(Span(start, end, role) for _open_index, start, end, role in ordered_inline_spans)
    writer._spans.sort(key=lambda span: (span.start, -(span.end - span.start)))


def _append_code_block(*, token: object, writer: _VisibleBufferWriter) -> None:
    """Append fence or indented code and safe Pygments spans over visible code only."""
    emitted_code: str = getattr(token, "content", "").removesuffix("\n")
    start, end = writer.append_styled_text(text=emitted_code, role="markdown-code")
    if getattr(token, "type", "") != "fence":
        return
    info: str = getattr(token, "info", "")
    if _is_diff_fence_info(info=info):
        _append_diff_line_spans(code=emitted_code, start=start, writer=writer)
    _append_code_token_spans(code=emitted_code, info=info, start=start, end=end, writer=writer)


def _append_code_token_spans(
    *, code: str, info: str, start: int, end: int, writer: _VisibleBufferWriter
) -> None:
    """Add Pygments spans only if exact emitted-code reconstruction succeeds."""
    lexer: Optional[Lexer] = _resolve_supported_lexer(info=info)
    if lexer is None:
        return
    try:
        token_values: list[tuple[Token, str]] = list(lex(code, lexer))
    except Exception:
        return
    reconstructed: str = "".join(value for _, value in token_values)
    if reconstructed == f"{code}\n":
        token_values[-1] = (token_values[-1][0], token_values[-1][1].removesuffix("\n"))
        reconstructed = "".join(value for _, value in token_values)
    if reconstructed != code:
        return
    offset: int = start
    for token_type, value in token_values:
        next_offset: int = offset + len(value)
        if value:
            writer.add_span(start=offset, end=next_offset, role=_role_for_token(token_type=token_type))
        offset = next_offset
    if offset != end:
        _LOGGER.warning("markdown_compilation_invariant_failed", extra={"raw_length": len(code)})


def _is_diff_fence_info(*, info: str) -> bool:
    """Return whether complete trimmed fence info selects diff line roles."""
    return info.strip().lower() in _DIFF_LEXER_NAMES


def _append_diff_line_spans(*, code: str, start: int, writer: _VisibleBufferWriter) -> None:
    """Add line-level diff roles without modifying the emitted visible code text."""
    offset: int = start
    for line in code.splitlines(keepends=True):
        line_end: int = offset + len(line.rstrip("\n"))
        writer.add_span(start=offset, end=line_end, role=_role_for_diff_line(line=line))
        offset += len(line)
    if code and not code.endswith("\n"):
        return


def _role_for_diff_line(*, line: str) -> str:
    """Map one exact visible diff line to its semantic presentation role."""
    if line.startswith(("+++", "---")):
        return "markdown-code-diff-file"
    if line.startswith("@@"):
        return "markdown-code-diff-hunk"
    if line.startswith("+"):
        return "markdown-code-diff-added"
    if line.startswith("-"):
        return "markdown-code-diff-removed"
    return "markdown-code"


def _resolve_supported_lexer(*, info: str) -> Optional[Lexer]:
    """Resolve only exact approved case-insensitive fence-info aliases."""
    lexer_name: Optional[str] = _SUPPORTED_LEXER_ALIASES.get(info.strip().lower())
    if lexer_name is None:
        return None
    try:
        return get_lexer_by_name(lexer_name)
    except Exception:
        return None


def _role_for_token(*, token_type: Token) -> str:
    """Map a Pygments token category to a theme semantic role."""
    if token_type in Comment:
        return "markdown-code-comment"
    if token_type in Keyword:
        return "markdown-code-keyword"
    if token_type in String or token_type in Literal.String:
        return "markdown-code-string"
    if token_type in Number or token_type in Literal.Number:
        return "markdown-code-number"
    if token_type in Name:
        return "markdown-code-name"
    return "markdown-code-punctuation"


def _plain_visible_fallback(*, raw_markdown: str) -> MarkdownContentDAO:
    """Return the recoverable raw-as-visible fallback without presentation spans."""
    return MarkdownContentDAO(raw_markdown=raw_markdown, visible_text=raw_markdown, spans=())


def _resolve_semantic_spans(*, spans: tuple[Span, ...], theme_variables: dict[str, str]) -> tuple[Span, ...]:
    """Resolve pure compiler roles at a mounted body rendering boundary."""
    return tuple(
        Span(span.start, span.end, Style.parse(f"${span.style}", variables=theme_variables)) for span in spans
    )
