"""Streaming thinking-segment widget for transcript-visible reasoning summaries."""

from __future__ import annotations

from collections.abc import Callable
from typing import Optional

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.timer import Timer

from src.agents.slo_agent.message_text import merge_reasoning_delta
from src.tui.widgets.assistant_stream_block import AssistantStreamBlock, FollowSnapshotDAO
from src.tui.widgets.compiled_markdown_body import CompiledMarkdownBody
from src.tui.widgets.markdown_content_compiler import (
    MarkdownContentCompiler,
    MarkdownContentDAO,
    StreamingMarkdownCompiler,
)

__all__ = ["AssistantStreamThinkingBlock"]

_STREAM_FLUSH_INTERVAL_SECONDS: float = 1.0 / 30.0
"""Coalescing cadence for streamed thinking renders (~30 fps)."""


class AssistantThinkingBody(CompiledMarkdownBody):
    """Thinking-only body whose compiled visible Markdown stays selectable.

    WHAT: Displays the compiled stabilized reasoning through the shared
    ``CompiledMarkdownBody``, which resolves theme spans and serves the visible
    buffer to native selection. Visibility stays with the owning block.
    WHO: ``AssistantStreamThinkingBlock`` owns one instance as ``_body``;
    ``Screen.get_selected_text`` queries it after a mouse selection.
    WHEN: Updated at every thinking render boundary; queried whenever the
    screen extracts selected text.
    """

    def set_source_text(self, *, text: str) -> None:
        """Show a full compile of ``text``.

        WHAT: A full-compile convenience kept for direct callers; the streaming
        block uses its own compiler instead.
        WHO: Tests and direct callers outside the streaming lifecycle.
        WHEN: Whenever a caller wants one complete reasoning text shown.

        Args:
            text (str): Stabilized raw Markdown to compile for the body.
        """
        self.show_compilation(compilation=MarkdownContentCompiler.compile(raw_markdown=text))


class AssistantStreamThinkingBlock(Vertical):
    """Render one chronological thinking segment of an assistant turn.

    WHAT: Own one reasoning buffer, its punctuation-aware merge and markdown
    stabilization, expansion state, and a coalesced rendering timer.
    WHO: ``TranscriptProjectionAdapter`` mounts and updates this widget for one segment;
    ``SloTUI`` consumes its shared rendered notification for scroll follow.
    WHEN: Mounted on the first non-empty ``thinking_delta`` for a segment and
    sealed by its matching normalized ``thinking_end`` or terminal run
    treatment. It owns no answer, terminal note, segment allocation, or
    copy-header behavior.
    """

    can_focus: bool = True

    DEFAULT_CSS = """
    AssistantStreamThinkingBlock {
        width: 100%;
        height: auto;
        margin: 0 0 1 0;
        padding: 0 1;
        background: transparent;
        border-left: solid $rule;
    }

    AssistantStreamThinkingBlock:hover {
        border-left: solid $text-muted;
    }

    AssistantStreamThinkingBlock .assistant-thinking-body {
        color: $thinking-text;
        text-style: italic;
        background: transparent;
    }
    """

    def __init__(
        self,
        *,
        force_expanded: Optional[bool] = None,
        follow_snapshot: Optional[Callable[[], FollowSnapshotDAO]] = None,
        markdown_compiler: Optional[StreamingMarkdownCompiler] = None,
    ) -> None:
        """Build an empty segment with a valid body before parent mount.

        WHAT: Constructs the single ``Static`` body and all segment-local state.
        WHO: ``SloTUI.mount_thinking_block`` constructs normal live/replay blocks.
        WHEN: Runs before Textual composes the parent; initial body construction
        avoids the mount-cycle rendering race documented in ``UserMessageBlock``.

        Args:
            force_expanded (Optional[bool]): Initial global expansion state.
                ``None``/``True`` show present reasoning; ``False`` retains but
                hides it. Defaults to None.
            follow_snapshot (Optional[Callable[[], FollowSnapshotDAO]]): Borrowed
                pre-mutation snapshot reader. Defaults to None.
            markdown_compiler (Optional[StreamingMarkdownCompiler]): Streaming
                compiler for this segment; tests inject a recording instance.
                Defaults to a new compiler owned by this block.
        """
        super().__init__()
        self._thinking_compiler: StreamingMarkdownCompiler = (
            markdown_compiler if markdown_compiler is not None else StreamingMarkdownCompiler()
        )
        self._follow_snapshot = follow_snapshot
        self._expanded: bool = True if force_expanded is None else force_expanded
        self._body: AssistantThinkingBody = AssistantThinkingBody(classes="assistant-thinking-body")
        self._body.display = False
        self._thinking_text: str = ""
        self._finalized: bool = False
        self._dirty: bool = False
        self._last_rendered: str = ""
        self._thinking_is_final: bool = False
        self._final_rendered_thinking: Optional[str] = None
        self._flush_timer: Optional[Timer] = None

    def compose(self) -> ComposeResult:
        """Yield the segment's sole thinking body.

        WHAT: Defines the widget tree for this presentation component.
        WHO: Textual calls it during mount.
        WHEN: Once per widget mount, after construction and before streaming.

        Yields:
            ComposeResult: The single thinking ``Static``.
        """
        yield self._body

    def on_unmount(self) -> None:
        """Flush and stop the segment timer before Textual removes the block.

        WHAT: Prevents a timer from outliving this widget and preserves a pending
        last frame.
        WHO: Textual invokes it during eviction, clear, or normal unmount.
        WHEN: Exactly once when the widget leaves the mounted transcript tree.
        """
        self._stop_flush_timer()

    @property
    def thinking_text(self) -> str:
        """Return this segment's accumulated reasoning text.

        WHAT: Exposes the stabilized reasoning buffer used for rendering and copy.
        WHO: Projector and widget tests assert against it; the production
            focused-copy path reads the same buffer through ``get_copyable_text``.
        WHEN: After deltas, repairs, or sealing, whenever a test inspects state.

        Returns:
            str: Stabilized reasoning text used by focused copy and tests.
        """
        return self._thinking_text

    @property
    def finalized(self) -> bool:
        """Return whether this thinking segment is settled.

        WHAT: Exposes whether the segment may still receive a later repair.
        WHO: ``SloTUI._is_block_live`` calls it during transcript-window eviction.
        WHEN: Read after mounts and during every window-enforcement pass.

        Returns:
            bool: True once a repair or terminal sweep seals the segment.
        """
        return self._finalized

    def append_thinking(self, *, delta: str) -> None:
        """Merge one visible reasoning delta and schedule a coalesced render.

        WHAT: Applies the extracted punctuation-aware delta merge, then marks the
        segment dirty.
        WHO: ``TranscriptProjectionAdapter`` calls it from a non-empty ``thinking_delta``.
        WHEN: Only while this widget remains unsealed; the projector identifies
        it by normalized ``block_id`` rather than iteration.

        Args:
            delta (str): Incremental reasoning fragment.
        """
        if self._finalized or not delta:
            return
        merged_text: str = merge_reasoning_delta(existing=self._thinking_text, delta=delta)
        self._thinking_text = self._stabilize_raw_thinking(text=merged_text)
        self._thinking_is_final = False
        self._final_rendered_thinking = None
        self._schedule_render()

    def set_thinking(self, *, content: str) -> None:
        """Replace partial text with completed reasoning truth.

        WHAT: Renders completed reasoning for an open segment. The flush still
            uses the streaming compiler: ``set_thinking`` is not a
            completed-truth boundary (spec 116 decision 2, deferred); the full
            compile happens at ``seal``.
        WHO: ``TranscriptProjectionAdapter`` calls it for a matching repair
            ``thinking_end`` and for replay, in both cases before the segment
            is sealed.
        WHEN: Only while the segment is open; a contentless implicit close
            leaves the segment open so its repair can still land, and a
            sealed segment rejects late or duplicate completed text.

        Args:
            content (str): Completed visible reasoning summary.
        """
        if self._finalized or not content:
            return
        self._thinking_text = self._stabilize_raw_thinking(text=content)
        self._dirty = True
        self._flush()

    def seal(self) -> None:
        """Finalize this segment without losing accumulated reasoning.

        WHAT: Stops future deltas and completed-text replacements, marks the
            text as completed truth, and flushes the final pending frame with
            its full compile (or reconciles an already-flushed one).
        WHO: ``TranscriptProjectionAdapter`` calls it after a completed repair, at a
            parent terminal sweep, or immediately after replay initialization.
        WHEN: Never merely because another iteration or an answer/tool event
            arrives; a contentless end leaves this segment open for its
            repair.
        """
        if self._finalized:
            return
        self._finalized = True
        self._thinking_is_final = True
        self._stop_flush_timer()

    def set_expanded(self, *, expanded: bool) -> None:
        """Apply the app-wide expand/collapse state without mutating text.

        WHAT: Re-renders visibility for the stored reasoning text.
        WHO: ``SloTUI._apply_global_expand_state`` discovers this method.
        WHEN: The operator presses the established expand/collapse binding.

        Args:
            expanded (bool): True displays available reasoning; False hides it.
        """
        if expanded == self._expanded:
            return
        snapshot = self._capture_follow_snapshot()
        self._expanded = expanded
        self._render_thinking()
        if self.is_mounted:
            self.post_message(AssistantStreamBlock.Rendered(snapshot=snapshot, source=self))

    def get_copyable_text(self) -> str:
        """Return reasoning-only text for the existing focused-copy path.

        WHAT: Hands the clipboard tier this segment's reasoning and nothing
            else; answer text lives on the sibling answer block.
        WHO: ``SloTUI._focused_block_text`` discovers it via the
            ``get_copyable_text`` protocol when this block holds focus.
        WHEN: The operator invokes the established copy-visible-text binding.

        Returns:
            str: This block's reasoning text, with no answer concatenation.
        """
        return self.visible_thinking_text

    @property
    def visible_thinking_text(self) -> str:
        """Return the thinking body's compiler-emitted visible text."""
        return self._body._visible_text

    def get_raw_markdown_for_copy(self) -> str:
        """Return stripped then stabilized raw Markdown for raw-copy."""
        return self._thinking_text

    def _schedule_render(self) -> None:
        """Choose immediate unmounted rendering or mounted timer coalescing.

        WHAT: Makes test/direct-construction updates synchronous and live updates
        bounded to the configured frame cadence.
        WHO: ``append_thinking`` calls it after accepting a delta.
        WHEN: Once per accepted streamed delta.
        """
        self._dirty = True
        if not self.is_mounted:
            self._flush()
            return
        self._ensure_flush_timer()

    def _ensure_flush_timer(self) -> None:
        """Start this segment's timer when a mounted dirty segment needs one.

        WHAT: Creates at most one interval timer for the current open widget.
        WHO: ``_schedule_render`` calls it only for mounted deltas.
        WHEN: The first delta after mount; no timer is started after sealing.
        """
        if self._flush_timer is not None or self._finalized:
            return
        self._flush_timer = self.set_interval(
            interval=_STREAM_FLUSH_INTERVAL_SECONDS,
            callback=self._flush,
            name="assistant-thinking-flush",
        )

    def _stop_flush_timer(self) -> None:
        """Flush pending text and tear down this segment's timer.

        WHAT: Guarantees the final dirty frame renders before the timer stops.
        WHO: ``seal`` and Textual ``on_unmount`` call it.
        WHEN: At every segment terminal boundary.
        """
        self._flush()
        if self._flush_timer is None:
            return
        self._flush_timer.stop()
        self._flush_timer = None

    def _flush(self) -> None:
        """Render changed text and post the established follow notification.

        WHAT: Performs at most one actual body update for a changed buffer or a
        completed text still awaiting its full compile. With nothing dirty it
        reconciles a completed segment whose last frame was already painted.
        WHO: The segment timer, eager completed-text update, and terminal paths call it.
        WHEN: At the coalescing cadence or an explicit completion/seal boundary.
        """
        if not self._dirty:
            self._reconcile_settled_thinking()
            return
        self._dirty = False
        if self._thinking_text == self._last_rendered and not self._is_final_thinking_render_pending():
            return
        snapshot = self._capture_follow_snapshot()
        self._last_rendered = self._thinking_text
        self._render_thinking()
        if self.is_mounted:
            self.post_message(AssistantStreamBlock.Rendered(snapshot=snapshot, source=self))

    def _reconcile_settled_thinking(self) -> None:
        """Show the full compile of an already-flushed completed segment if it differs.

        WHAT: Runs (or reuses) the completed-truth compile; an identical view
        captures nothing and posts nothing, a different one (for example a
        repaired forward reference) captures once, updates, and posts
        ``Rendered``. ``display`` is unchanged because the text is unchanged.
        WHO: ``_flush`` when no thinking text is dirty.
        WHEN: At ``seal`` (and any later idle flush) after the last streamed
        frame was already painted.
        """
        if not self._is_final_thinking_render_pending():
            return
        compilation: MarkdownContentDAO = self._compile_thinking()
        if self._body.is_showing_compilation(compilation=compilation):
            return
        snapshot = self._capture_follow_snapshot()
        self._last_rendered = self._thinking_text
        self._body.show_compilation(compilation=compilation)
        if self.is_mounted:
            self.post_message(AssistantStreamBlock.Rendered(snapshot=snapshot, source=self))

    def _capture_follow_snapshot(self) -> FollowSnapshotDAO:
        """Call the borrowed owner once, only while mounted and attached."""
        if self._follow_snapshot is None or not self.is_mounted or not self.is_attached:
            return FollowSnapshotDAO()
        return self._follow_snapshot()

    def _render_thinking(self) -> None:
        """Render stabilized reasoning and apply current expansion visibility.

        WHAT: Updates only this widget's body with muted italic compiler-visible
        ``Content``. Named
        ``_render_thinking`` rather than ``_render`` because Textual's
        ``Widget._render`` hook owns the plain name on every widget.
        WHO: ``_flush`` and ``set_expanded`` call it.
        WHEN: After a changed buffer flush or expansion-state transition.
        """
        self._body.show_compilation(compilation=self._compile_thinking())
        self._body.display = self._expanded and bool(self._thinking_text.strip())

    def _compile_thinking(self) -> MarkdownContentDAO:
        """Compile the reasoning incrementally while streaming, or in full once sealed.

        WHAT: Streaming text goes through ``compile_update``; completed truth
        goes through ``compile_final`` (cached, so a repeated render compiles
        nothing) and is recorded as rendered in full.
        WHO: ``_render_thinking`` and ``_reconcile_settled_thinking``.
        WHEN: At every thinking render boundary.

        Returns:
            MarkdownContentDAO: The compiled reasoning for this boundary.
        """
        if not self._thinking_is_final:
            return self._thinking_compiler.compile_update(raw_markdown=self._thinking_text).content
        self._final_rendered_thinking = self._thinking_text
        return self._thinking_compiler.compile_final(raw_markdown=self._thinking_text).content

    def _is_final_thinking_render_pending(self) -> bool:
        """Return whether completed reasoning has not yet had its full compile shown."""
        return self._thinking_is_final and self._final_rendered_thinking != self._thinking_text

    @classmethod
    def _stabilize_raw_thinking(cls, *, text: str) -> str:
        """Strip and stabilize the sole raw-thinking truth at every mutation boundary."""
        return cls._stabilize_reasoning_markdown(text=text.strip())

    @classmethod
    def _stabilize_reasoning_markdown(cls, *, text: str) -> str:
        """Normalize the extracted streamed-reasoning markdown glitches.

        Args:
            text (str): Raw accumulated reasoning text.

        Returns:
            str: Line-normalized Markdown source used for both rendering and selection.
        """
        normalized_lines: list[str] = []
        for line in text.splitlines():
            normalized_lines.append(cls._normalize_reasoning_line(line=line))
        return "\n".join(normalized_lines)

    @staticmethod
    def _normalize_reasoning_line(*, line: str) -> str:
        """Normalize one malformed streamed emphasis line.

        Args:
            line (str): One raw reasoning line.

        Returns:
            str: Corrected emphasis line or the original line.
        """
        stripped_line: str = line.strip()
        if (
            stripped_line.startswith("*")
            and not stripped_line.startswith("**")
            and stripped_line.endswith("**")
            and stripped_line.count("*") == 3
        ):
            return f"**{stripped_line[1:-2].strip()}**"
        if stripped_line.startswith("*") and stripped_line.endswith("*") and stripped_line.count("*") == 2:
            return f"**{stripped_line[1:-1].strip()}**"
        return line
