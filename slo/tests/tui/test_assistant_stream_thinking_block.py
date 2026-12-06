"""Tests for thinking streaming and dual raw/visible Markdown buffers."""

from __future__ import annotations

from src.tui.components.chat_transcript.component import ChatTranscriptComponent
import asyncio
import random
from collections.abc import Callable
from pathlib import Path
from typing import Optional
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from textual.geometry import Offset
from textual.pilot import Pilot
from textual.selection import SELECT_ALL, Selection

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.message_text import merge_reasoning_delta
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.tui.app import SloTUI
from src.tui.widgets.assistant_stream_thinking_block import AssistantStreamThinkingBlock
from src.tui.widgets.markdown_content_compiler import MarkdownContentCompiler
from tests.tui.streaming_markdown_corpus import (
    EQUIVALENCE_CORPUS,
    STREAM_DELTA_SIZE,
    STREAM_UNIT,
    RecordingStreamingMarkdownCompiler,
)

_THINKING_STREAM_DELTA: str = "\n\n" + STREAM_UNIT
"""``STREAM_UNIT`` with its leading paragraph separator.

Stabilisation strips the trailing ``"\n\n"`` of every accepted delta, so a bare
``STREAM_UNIT`` would be merged as ``"```# Unit"`` and leave its fence open for
the rest of the stream; reasoning summaries arrive separated by blank lines.
"""


async def _wait_until(*, pilot: Pilot, predicate: Callable[[], bool], timeout_seconds: float = 5.0) -> None:
    """Poll the running app until ``predicate`` holds, failing after ``timeout_seconds``."""
    async with asyncio.timeout(timeout_seconds):
        while not predicate():
            await pilot.pause(delay=0.01)


def _build_session() -> SloAgentSession:
    """Build a deterministic session for mounted thinking-stream tests."""
    return SloAgentSession(
        agent=SloAgent(llm=FauxChatModel(responses=[AIMessage(content="unused")])),
        workdir=Path(".").resolve(),
        session_id=str(uuid4()),
    )


class TestAssistantStreamThinkingBlock:
    """Thinking source stabilization and compiler-visible rendering."""

    def test_stabilizes_raw_once_then_compiles_visible_markdown(self) -> None:
        """Thinking raw-copy returns stripped/stabilized Markdown while normal copy is visible."""
        block = AssistantStreamThinkingBlock()
        block.append_thinking(delta="  *plan first*  ")
        assert block.thinking_text == "**plan first**"
        assert block.get_raw_markdown_for_copy() == "**plan first**"
        assert block.get_copyable_text() == "plan first"

    def test_stabilizes_replacement_before_any_render_flush(self) -> None:
        """Raw-copy cannot return unstripped provider content before the render timer fires."""
        block = AssistantStreamThinkingBlock()
        block.set_thinking(content="  *plan*  ")
        assert block.get_raw_markdown_for_copy() == "**plan**"

    def test_visible_selection_uses_compiled_thinking_buffer(self) -> None:
        """A bounded native range extracts visible text rather than source delimiters."""
        block = AssistantStreamThinkingBlock()
        block.set_thinking(content="# alpha bravo")
        selected: Optional[tuple[str, str]] = block._body.get_selection(
            Selection(start=Offset(x=6, y=0), end=Offset(x=11, y=0))
        )
        assert selected == ("bravo", "\n")
        assert block._body.get_selection(SELECT_ALL) == ("alpha bravo", "\n")

    def test_contentless_and_sealed_lifecycle_semantics_are_preserved(self) -> None:
        """A sealed segment rejects later stream/replay repairs as before the renderer change."""
        block = AssistantStreamThinkingBlock()
        block.append_thinking(delta="before")
        block.seal()
        block.set_thinking(content="after")
        block.append_thinking(delta="after")
        assert block.finalized is True
        assert block.thinking_text == "before"

    def test_expansion_preserves_compiled_buffer(self) -> None:
        """Collapse only changes visibility and never changes raw or visible text ownership."""
        block = AssistantStreamThinkingBlock()
        block.set_thinking(content="# hello")
        block.set_expanded(expanded=False)
        assert block._body.display is False
        block.set_expanded(expanded=True)
        assert block._body.display is True
        assert block.get_copyable_text() == "hello"

    def test_spacing_merge_decisions_remain_intact(self) -> None:
        """Fragment repair stays outside the compiler boundary."""
        block = AssistantStreamThinkingBlock()
        for delta in ["I", "need", "to", "plan", ",", "not", "re", "-", "plan"]:
            block.append_thinking(delta=delta)
        assert block.thinking_text == "I need to plan, not re-plan"

    @pytest.mark.asyncio
    async def test_mounted_seal_flushes_last_dirty_thinking(self) -> None:
        """Mounted finalization still flushes its last raw value and stops the timer."""
        app = SloTUI(session=_build_session())
        async with app.run_test() as pilot:
            block = AssistantStreamThinkingBlock()
            assert app.query_one(ChatTranscriptComponent)._transcript_content is not None
            await app.query_one(ChatTranscriptComponent)._transcript_content.mount(block)
            block._thinking_text = "# tail"
            block._dirty = True
            block.seal()
            await pilot.pause()
            assert block._last_rendered == "# tail"
            assert block.get_copyable_text() == "tail"
            assert block._flush_timer is None


class TestIncrementalThinkingRendering:
    """Streamed thinking re-compiles only its tail yet always shows a full compile (116.a.2)."""

    @pytest.mark.parametrize("name", sorted(name for name in EQUIVALENCE_CORPUS if name != "crlf"))
    def test_every_streamed_delta_matches_a_full_compile_of_the_stabilised_text(self, name: str) -> None:
        """A1: after every seeded delta the body shows the full compile of the stabilised text."""
        source: str = EQUIVALENCE_CORPUS[name]
        sizes = random.Random(116)
        block = AssistantStreamThinkingBlock(markdown_compiler=RecordingStreamingMarkdownCompiler())
        expected_text: str = ""
        offset: int = 0
        while offset < len(source):
            delta: str = source[offset : offset + sizes.randint(1, 25)]
            offset += len(delta)
            if delta:
                merged: str = merge_reasoning_delta(existing=expected_text, delta=delta)
                expected_text = AssistantStreamThinkingBlock._stabilize_raw_thinking(text=merged)
            block.append_thinking(delta=delta)
            assert block.thinking_text == expected_text
            assert (
                block.visible_thinking_text
                == MarkdownContentCompiler.compile(raw_markdown=block.thinking_text).visible_text
            )

    @pytest.mark.asyncio
    async def test_mounted_stream_compiles_a_bounded_tail_per_flush(self) -> None:
        """A2: every timer flush of a long multi-block stream compiles a bounded tail."""
        recorder = RecordingStreamingMarkdownCompiler()
        app = SloTUI(session=_build_session())
        async with app.run_test() as pilot:
            transcript_content = app.query_one(ChatTranscriptComponent)._transcript_content
            assert transcript_content is not None
            block = AssistantStreamThinkingBlock(markdown_compiler=recorder)
            await transcript_content.mount(block)
            for _ in range(40):
                frames_before: int = len(recorder.update_frames)
                block.append_thinking(delta=_THINKING_STREAM_DELTA)
                await _wait_until(pilot=pilot, predicate=lambda: len(recorder.update_frames) > frames_before)
            assert all(frame.compiled_characters <= 3 * len(STREAM_UNIT) for frame in recorder.update_frames)
            assert recorder.update_frames[-1].frozen_characters > 0
            assert (
                block.visible_thinking_text
                == MarkdownContentCompiler.compile(raw_markdown=block.thinking_text).visible_text
            )

    def test_completed_truth_compiles_in_full_once(self) -> None:
        """A3: streaming, set_thinking(same) and seal cost exactly one full compile of the text."""
        recorder = RecordingStreamingMarkdownCompiler()
        block = AssistantStreamThinkingBlock(markdown_compiler=recorder)
        text: str = (STREAM_UNIT * 3).strip()
        block.append_thinking(delta=text)
        block.set_thinking(content=text)
        block.seal()
        assert block.thinking_text == text
        assert sum(frame.compiled_characters for frame in recorder.final_frames) == len(block.thinking_text)
        assert block.visible_thinking_text == MarkdownContentCompiler.compile(raw_markdown=text).visible_text

    def test_replaced_reasoning_resets_the_frozen_part(self) -> None:
        """A4: completed text that rewrites the streamed prefix shows no stale frozen output."""
        recorder = RecordingStreamingMarkdownCompiler()
        block = AssistantStreamThinkingBlock(markdown_compiler=recorder)
        for delta in ("para1", "\n\npara2", "\n\npara3"):
            block.append_thinking(delta=delta)
        assert block.thinking_text == "para1\n\npara2\n\npara3"
        assert recorder.update_frames[-1].frozen_characters > 0
        block.set_thinking(content="Different\n\ntext")
        assert block.thinking_text == "Different\n\ntext"
        assert (
            block.visible_thinking_text
            == MarkdownContentCompiler.compile(raw_markdown="Different\n\ntext").visible_text
        )
        assert "para1" not in block.visible_thinking_text


class TestIncrementalThinkingJourney:
    """A real prompt run streams thinking whose final view equals a full compile (A6)."""

    @pytest.mark.asyncio
    async def test_streamed_thinking_matches_a_full_compile_after_the_run(self) -> None:
        """A6: a FauxChatModel script streams five units of thinking in 13-char parts, then an answer."""
        thinking: str = STREAM_UNIT * 5
        chunks: list[AIMessageChunk] = [
            AIMessageChunk(
                content=[{"type": "thinking", "thinking": thinking[offset : offset + STREAM_DELTA_SIZE]}]
            )
            for offset in range(0, len(thinking), STREAM_DELTA_SIZE)
        ]
        chunks.append(AIMessageChunk(content=[{"type": "text", "text": "Done."}]))
        session = SloAgentSession(
            agent=SloAgent(
                llm=FauxChatModel(
                    responses=[FauxChatModel.assistant_message(content="Done.")], chunk_scripts=[chunks]
                ),
                tools=[],
            ),
            workdir=Path(".").resolve(),
            session_id=str(uuid4()),
        )
        app = SloTUI(session=session)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app._input is not None
            app._input.load_text("go")
            await pilot.press("enter")

            def _session_idle() -> bool:
                """Return whether no run is in flight and a thinking block was sealed."""
                poller = app._session.channel_poller
                running: bool = app._in_flight_task is not None or (poller is not None and poller.busy)
                blocks: list[AssistantStreamThinkingBlock] = list(
                    app.query(selector=AssistantStreamThinkingBlock)
                )
                return not running and bool(blocks) and blocks[-1].finalized

            await _wait_until(pilot=pilot, predicate=_session_idle, timeout_seconds=15.0)
            await pilot.pause()
            block: AssistantStreamThinkingBlock = list(app.query(selector=AssistantStreamThinkingBlock))[-1]
            assert block.finalized is True
            assert block.thinking_text
            assert (
                block.get_copyable_text()
                == MarkdownContentCompiler.compile(raw_markdown=block.thinking_text).visible_text
            )
