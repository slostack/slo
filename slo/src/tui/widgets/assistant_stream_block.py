"""Streaming assistant-answer widget for transcript-visible answer text."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional

from textual.widget import Widget

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.timer import Timer

from src.tui.widgets.compiled_markdown_body import CompiledMarkdownBody
from src.tui.widgets.literal_text_static import LiteralTextStatic
from src.tui.widgets.markdown_content_compiler import (
    MarkdownContentCompiler,
    MarkdownContentDAO,
    StreamingMarkdownCompiler,
)

__all__ = ["AssistantStreamBlock"]

_STREAM_FLUSH_INTERVAL_SECONDS: float = 1.0 / 30.0
"""Coalescing cadence for streamed answer renders (~30 fps)."""


@dataclass(frozen=True)
class FollowSnapshotDAO:
    """Immutable pre-mutation viewport intent, invalid without an attached owner."""

    was_following: bool = False
    transcript_version: int = -1
    viewport_revision: int = -1


class AssistantAnswerBody(CompiledMarkdownBody):
    """Answer-only body whose compiled visible Markdown remains selectable.

    WHAT: Adds the answer display policy to ``CompiledMarkdownBody``: the surface
    is hidden while the answer has no visible text. Theme resolution and native
    selection live in the base.
    WHO: ``AssistantStreamBlock`` owns one instance as ``_answer_body``;
    ``Screen.get_selected_text`` queries it after a mouse selection.
    WHEN: Updated at every answer render boundary; queried whenever the
    screen extracts selected text.
    """

    def show_compilation(self, *, compilation: MarkdownContentDAO) -> None:
        """Display a compiled answer, hiding the surface when it has no visible text.

        WHAT: Shows the surface before painting non-empty text; paints the empty
        visual and then hides the surface for an empty answer.
        WHO: ``AssistantStreamBlock`` render paths and ``show_answer``.
        WHEN: At an answer render boundary.

        Args:
            compilation (MarkdownContentDAO): Compiled answer to display.
        """
        if not compilation.visible_text:
            super().show_compilation(compilation=compilation)
            self.display = False
            return
        self.display = True
        super().show_compilation(compilation=compilation)

    def show_answer(self, *, text: str) -> None:
        """Compile raw Markdown in full and display it.

        WHAT: A full-compile convenience for direct callers; the streaming block
        uses its own compiler instead.
        WHO: Tests and direct callers outside the streaming lifecycle.
        WHEN: Whenever a caller wants one complete answer shown.

        Args:
            text (str): Raw assistant answer text.
        """
        self.show_compilation(compilation=MarkdownContentCompiler.compile(raw_markdown=text))


class AssistantStreamBlock(Vertical):
    """Render one in-flight assistant answer.

    WHAT: Owns answer text, answer rendering/coalescing, terminal state, and
    the optional title prefix. Copy behaviour lives entirely on the shared
    TUI clipboard paths (focus-chord and mouse selection); no card-local copy
    control exists after ``72.a.3``.
    WHO: ``TranscriptProjectionAdapter`` updates it for ``text_*`` and terminal events.
    WHEN: One block is mounted per outer-loop answer iteration. Thinking renders
    in a separate ``AssistantStreamThinkingBlock`` segment.
    """

    class Rendered(Message):
        """Posted after either assistant-side widget flushes a changed buffer.

        Both ``AssistantStreamBlock`` (answer updates) and
        ``AssistantStreamThinkingBlock`` (reasoning updates) post this shared
        message after their coalescing timer applies a ``Static.update``. The
        app handles it to re-check scroll-follow: because the timer fires
        *after* the per-mount ``_restore_follow_after_mutation`` has already
        run, the ``Static.update`` expands ``max_scroll_y`` without a
        scroll-end call. This message lets the app schedule a scroll
        restoration on the next refresh.

        ``was_following`` carries the pre-flush follow state so the app can
        restore scroll-end when the viewport was at the bottom before the
        ``Static.update`` expanded ``max_scroll_y``.
        """

        def __init__(self, *, snapshot: FollowSnapshotDAO, source: Widget) -> None:
            """Transport the exact captured intent and emitting widget without recapture."""
            super().__init__()
            self.snapshot = snapshot
            self.source = source

        @property
        def was_following(self) -> bool:
            """Expose captured following intent for observation only."""
            return self.snapshot.was_following

    can_focus: bool = True

    DEFAULT_CSS = """
    AssistantStreamBlock .sub-agent-label {
        color: $text-muted;
        text-style: dim;
        margin: 0 0 0 0;
        padding: 0 1;
    }

    AssistantStreamBlock {
        width: 100%;
        height: auto;
        margin: 1 0 1 0;
        padding: 0 1;
        background: transparent;
    }

    AssistantStreamBlock .assistant-answer-body {
        color: $text;
        background: transparent;
        text-style: none;
    }

    AssistantStreamBlock .assistant-stream-caret {
        color: $text-muted;
        text-style: none;
    }

    AssistantStreamBlock .assistant-terminal-warning {
        color: $warning;
        text-style: italic;
    }
    """

    def __init__(
        self,
        *,
        title_prefix: Optional[str] = None,
        follow_snapshot: Optional[Callable[[], FollowSnapshotDAO]] = None,
        markdown_compiler: Optional[StreamingMarkdownCompiler] = None,
    ) -> None:
        """Seed an empty assistant answer block.

        Args:
            title_prefix (Optional[str]): When set, renders a dim single-line
                label above the block's content using the ``sub-agent-label``
                CSS class. ``None`` (default) produces no label and the block
                renders identically to the pre-feature behaviour.
            follow_snapshot (Optional[Callable[[], FollowSnapshotDAO]]): Borrowed
                pre-mutation snapshot reader. Defaults to None.
            markdown_compiler (Optional[StreamingMarkdownCompiler]): Streaming
                compiler for this answer; tests inject a recording instance.
                Defaults to a new compiler owned by this block.
        """
        super().__init__()
        self._answer_compiler: StreamingMarkdownCompiler = (
            markdown_compiler if markdown_compiler is not None else StreamingMarkdownCompiler()
        )
        self._follow_snapshot = follow_snapshot
        self._title_prefix: Optional[str] = title_prefix
        self._label: Optional[LiteralTextStatic] = (
            LiteralTextStatic(title_prefix, classes="sub-agent-label") if title_prefix else None
        )
        self._answer_body: AssistantAnswerBody = AssistantAnswerBody(classes="assistant-answer-body")
        self._answer_body.display = False
        self._terminal_note: LiteralTextStatic = LiteralTextStatic("", classes="assistant-terminal-warning")
        self._terminal_note.display = False
        self._answer_text: str = ""
        self._terminal_note_text: str = ""
        self._finalized: bool = False
        self._answer_dirty: bool = False
        self._last_rendered_answer: str = ""
        self._answer_is_final: bool = False
        self._final_rendered_answer: Optional[str] = None
        self._flush_timer: Optional[Timer] = None

    def compose(self) -> ComposeResult:
        """Compose the visible child widgets.

        Yields the optional label first, then the two logical transcript
        regions (answer, terminal note). Omits the label when ``title_prefix``
        was not supplied.

        Yields:
            ComposeResult: Optional label then the answer-side regions.
        """
        if self._label is not None:
            yield self._label
        yield self._answer_body
        yield self._terminal_note

    def on_unmount(self) -> None:
        """Flush and cancel the timer when the block leaves the DOM."""
        self._stop_flush_timer()

    def _ensure_flush_timer(self) -> None:
        """Start the coalescing timer on the first streamed delta, if mounted.

        Called by the answer scheduler. No-op when unmounted (the scheduler
        renders synchronously instead), when already running, or once finalized.
        """
        if self._flush_timer is None and self.is_mounted and not self._finalized:
            self._flush_timer = self.set_interval(
                interval=_STREAM_FLUSH_INTERVAL_SECONDS,
                callback=self._flush_dirty_regions,
                name="assistant-stream-flush",
            )

    def _stop_flush_timer(self) -> None:
        """Flush any pending render, then stop and drop the coalescing timer.

        Flushing first guarantees the last streamed frame is on screen before
        the timer dies, so finalize/seal/abort/failure never drop the final
        (<=1 frame) of accumulated text. Called on unmount and every
        finalization path.
        """
        self._flush_dirty_regions()
        if self._flush_timer is not None:
            self._flush_timer.stop()
            self._flush_timer = None

    def _flush_dirty_regions(self) -> None:
        """Flush a changed answer and emit the shared scroll-follow message.

        WHAT: Retains the existing answer timer callback name while making one
        answer-only render decision. With nothing dirty it reconciles a
        completed answer that has not had its full compile yet.
        WHO: The answer timer and terminal paths call it.
        WHEN: After answer deltas or at an answer terminal boundary.
        """
        if not self._answer_dirty:
            self._reconcile_settled_answer()
            return
        snapshot = self._capture_follow_snapshot()
        self._flush_answer()
        if self.is_mounted:
            self.post_message(self.Rendered(snapshot=snapshot, source=self))

    def _reconcile_settled_answer(self) -> None:
        """Show the full compile of an already-flushed completed answer if it differs.

        WHAT: Runs (or reuses) the completed-truth compile; an identical view
        captures nothing and posts nothing, a different one (for example a
        repaired forward reference) captures once, updates, and posts
        ``Rendered``.
        WHO: ``_flush_dirty_regions`` when no answer text is dirty.
        WHEN: At ``seal`` (and any later idle flush) after the last streamed
        frame was already painted.
        """
        if not self._is_final_answer_render_pending():
            return
        compilation: MarkdownContentDAO = self._compile_answer()
        if self._answer_body.is_showing_compilation(compilation=compilation):
            return
        snapshot = self._capture_follow_snapshot()
        self._last_rendered_answer = self._answer_text
        self._answer_body.show_compilation(compilation=compilation)
        if self.is_mounted:
            self.post_message(self.Rendered(snapshot=snapshot, source=self))

    def _capture_follow_snapshot(self) -> FollowSnapshotDAO:
        """Call the borrowed owner once, only while mounted and attached."""
        if self._follow_snapshot is None or not self.is_mounted or not self.is_attached:
            return FollowSnapshotDAO()
        return self._follow_snapshot()

    def _flush_answer(self) -> None:
        """Render the accumulated answer, skipping work when text is unchanged.

        Clears the answer dirty flag and re-renders only when the accumulated
        text differs from the last rendered snapshot or a completed answer
        still needs its full compile, so an idle tick costs nothing.
        """
        self._answer_dirty = False
        if self._answer_text == self._last_rendered_answer and not self._is_final_answer_render_pending():
            return
        self._last_rendered_answer = self._answer_text
        self._render_answer()

    def _schedule_answer_render(self) -> None:
        """Mark the answer dirty; render now when unmounted, else coalesce.

        Called by ``append_text``. When mounted, the coalescing timer performs
        the ``Static.update`` on the next tick so a burst of deltas produces
        one render per frame. Before mount (direct unit-test construction,
        ``is_mounted`` is ``False``) there is no timer, so we render
        synchronously to preserve the direct-assertion widget contract.
        """
        self._answer_dirty = True
        if not self.is_mounted:
            self._flush_answer()
            return
        self._ensure_flush_timer()

    @property
    def answer_text(self) -> str:
        """Return accumulated answer text.

        Returns:
            str: Raw answer text used by terminal treatment and focused copy.
        """
        return self._answer_text

    @property
    def terminal_note_text(self) -> str:
        """Return the terminal note text.

        Returns:
            str: Terminal note text.
        """
        return self._terminal_note_text

    @property
    def finalized(self) -> bool:
        """Return whether the block has been finalized.

        Returns:
            bool: True when the block should stop accepting deltas.
        """
        return self._finalized

    def get_copyable_text(self) -> str:
        """Return the visible answer, compiling a direct raw test/update assignment if needed.

        Returns:
            str: This block's visible answer, never a reasoning segment.
        """
        if self._answer_text != self._answer_body.raw_markdown:
            self._answer_body.show_compilation(compilation=self._compile_answer())
        return self.visible_answer_text

    @property
    def visible_answer_text(self) -> str:
        """Return the answer body's compiler-emitted visible text."""
        return self._answer_body.visible_text

    def get_raw_markdown_for_copy(self) -> str:
        """Return the complete raw Markdown for the explicit raw-copy action."""
        return self._answer_text

    def append_text(self, *, delta: str) -> None:
        """Append visible assistant answer text.

        Args:
            delta (str): Incremental assistant answer text.
        """
        if self._finalized or not delta:
            return
        self._answer_text += delta
        self._answer_is_final = False
        self._final_rendered_answer = None
        self._schedule_answer_render()

    def set_answer(self, *, content: str) -> None:
        """Replace the visible answer text with the provider's completed text.

        The flush still uses the streaming compiler: ``set_answer`` is not a
        completed-truth boundary (spec 116 decision 2, deferred); the full
        compile happens at ``finalize``, ``seal``, abort or failure.

        Args:
            content (str): Completed visible answer text.
        """
        if self._finalized or not content:
            return
        self._answer_text = content
        self._answer_dirty = True
        self._flush_dirty_regions()

    def finalize(self, *, final_text: str) -> None:
        """Finalize the block using completed assistant text.

        The completed assistant text from the runtime is the source of truth and
        overwrites any in-flight streamed answer. Marks the final text dirty,
        then stops the timer — which flushes it synchronously first, so the final
        answer is on screen immediately and no later tick fires.

        Args:
            final_text (str): Completed assistant answer text.
        """
        if self._finalized:
            return
        self._answer_text = final_text
        self._answer_dirty = True
        self._finalized = True
        self._answer_is_final = True
        self._stop_flush_timer()

    def mark_aborted(self) -> None:
        """Mark the block as aborted while preserving partial content."""
        if self._finalized:
            return
        self._finish_with_warning(text="(aborted)")

    def mark_failed(self, *, error_message: str) -> None:
        """Mark the block as failed while preserving partial content.

        Args:
            error_message (str): One-line user-visible error summary.
        """
        if self._finalized:
            return
        self._finish_with_warning(text=f"(error: {error_message})")

    def _finish_with_warning(self, *, text: str) -> None:
        """Capture once before terminal layout changes, including a pending answer.

        Abort and failure use one render transaction even without a dirty answer.
        Flushing the answer directly prevents the timer cleanup from recapturing
        after the warning has already changed the viewport. The answer is
        completed truth before that flush, so it is the final full render.
        """
        snapshot = self._capture_follow_snapshot()
        self._terminal_note_text = text
        self._terminal_note.display = True
        self._terminal_note.update(text)
        self._finalized = True
        self._answer_is_final = True
        self._flush_answer()
        self._stop_flush_timer()
        if self.is_mounted:
            self.post_message(self.Rendered(snapshot=snapshot, source=self))

    def seal(self) -> None:
        """Mark the block finalized without overwriting any streamed content.

        Called by ``TranscriptProjectionAdapter._finalize_completed_run`` when
        ``run_completed`` fires with no confirmed final text. Stops the block
        from accepting further ``append_text`` deltas while preserving
        whatever was already streamed into the answer region. Flushes pending
        dirty regions before stopping the timer so the last streamed delta is
        always on screen.
        """
        if self._finalized:
            return
        self._finalized = True
        self._answer_is_final = True
        self._stop_flush_timer()

    def _render_answer(self) -> None:
        """Render the current answer on the answer surface.

        WHAT: Compiles the accumulated raw answer for this boundary and hands
        it to the answer surface, which renders compiler-visible ``Content``
        or hides itself when no answer text exists.
        WHO: ``_flush_answer`` calls it after accepted streamed or final text.
        WHEN: Runs at an answer render boundary.
        """
        self._answer_body.show_compilation(compilation=self._compile_answer())

    def _compile_answer(self) -> MarkdownContentDAO:
        """Compile the answer incrementally while streaming, or in full once completed.

        WHAT: Streaming text goes through ``compile_update``; completed truth
        goes through ``compile_final`` and is recorded as rendered in full.
        WHO: ``_render_answer``, ``_reconcile_settled_answer`` and
        ``get_copyable_text``.
        WHEN: At every answer render boundary.

        Returns:
            MarkdownContentDAO: The compiled answer for this boundary.
        """
        if not self._answer_is_final:
            return self._answer_compiler.compile_update(raw_markdown=self._answer_text).content
        self._final_rendered_answer = self._answer_text
        return self._answer_compiler.compile_final(raw_markdown=self._answer_text).content

    def _is_final_answer_render_pending(self) -> bool:
        """Return whether completed answer text has not yet had its full compile shown."""
        return self._answer_is_final and self._final_rendered_answer != self._answer_text
