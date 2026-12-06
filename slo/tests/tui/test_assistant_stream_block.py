"""Tests for answer streaming, finalization, and dual raw/visible buffers."""

from __future__ import annotations

from src.tui.components.chat_transcript.component import ChatTranscriptComponent
import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Optional
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from textual.content import Content
from textual.geometry import Offset
from textual.pilot import Pilot
from textual.selection import SELECT_ALL, Selection

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.tui.app import SloTUI
from src.tui.widgets.assistant_stream_block import AssistantStreamBlock
from src.tui.widgets.markdown_content_compiler import MarkdownContentCompiler
from tests.tui.streaming_markdown_corpus import (
    REFERENCE_EXCEPTION_CORPUS,
    STREAM_DELTA_SIZE,
    STREAM_UNIT,
    RecordingStreamingMarkdownCompiler,
)


def _build_session() -> SloAgentSession:
    """Build a deterministic session for mounted streaming tests."""
    return SloAgentSession(
        agent=SloAgent(llm=FauxChatModel(responses=[AIMessage(content="unused")])),
        workdir=Path(".").resolve(),
        session_id=str(uuid4()),
    )


async def _wait_until(*, pilot: Pilot, predicate: Callable[[], bool], timeout_seconds: float = 5.0) -> None:
    """Poll the running app until ``predicate`` holds, failing after ``timeout_seconds``."""
    async with asyncio.timeout(timeout_seconds):
        while not predicate():
            await pilot.pause(delay=0.01)


class TestAssistantStreamBlock:
    """Answer body output and complete-copy behavior."""

    def test_answer_keeps_raw_accumulator_and_renders_visible_markdown(self) -> None:
        """Heading, emphasis, links, and fences compile into a separate visible buffer."""
        raw = "# Plan\n\nRead **AGENTS.md** and [guide](https://example.test).\n\n```python\nvalue = 1\n```"
        block = AssistantStreamBlock()
        block.append_text(delta=raw)
        assert block.answer_text == raw
        assert str(block._answer_body.content) == "Plan\n\nRead AGENTS.md and guide.\n\nvalue = 1"
        assert block.get_copyable_text() == "Plan\n\nRead AGENTS.md and guide.\n\nvalue = 1"
        assert block.get_raw_markdown_for_copy() == raw

    def test_visible_selection_is_bounded_to_compiled_text(self) -> None:
        """Selection extraction never attempts to map visible offsets back to raw Markdown."""
        block = AssistantStreamBlock()
        block.append_text(delta="# alpha bravo")
        selected: Optional[tuple[str, str]] = block._answer_body.get_selection(
            Selection(start=Offset(x=6, y=0), end=Offset(x=11, y=0))
        )
        assert selected == ("bravo", "\n")
        assert block._answer_body.get_selection(SELECT_ALL) == ("alpha bravo", "\n")

    def test_empty_finalization_hides_and_unselects_answer(self) -> None:
        """A terminal empty answer clears stale visible state while raw accumulator becomes empty."""
        block = AssistantStreamBlock()
        block.append_text(delta="partial")
        block.finalize(final_text="")
        assert block._answer_body.display is False
        assert block.get_copyable_text() == ""
        assert block.get_raw_markdown_for_copy() == ""

    def test_css_remains_bare_and_padded_without_card_copy_controls(self) -> None:
        """The compiler rewire preserves transcript visual ownership and no local copy UI."""
        assert "padding: 0 1;" in AssistantStreamBlock.DEFAULT_CSS
        assert "background: transparent;" in AssistantStreamBlock.DEFAULT_CSS
        children = list(AssistantStreamBlock().compose())
        assert len(children) == 2


class TestAssistantStreamBlockStreaming:
    """Existing answer stream coalescing/finalization decisions remain intact."""

    def test_unmounted_append_renders_synchronously(self) -> None:
        """Direct construction retains immediate rendering for existing callers."""
        block = AssistantStreamBlock()
        block.append_text(delta="Hello")
        assert block._last_rendered_answer == "Hello"
        assert block._answer_dirty is False

    def test_finalization_preserves_completed_raw_truth(self) -> None:
        """Final output replaces streamed raw truth before the final compiler render."""
        block = AssistantStreamBlock()
        block.append_text(delta="partial")
        block.finalize(final_text="# final")
        assert block.finalized is True
        assert block.answer_text == "# final"
        assert block.get_copyable_text() == "final"

    @pytest.mark.asyncio
    async def test_mounted_seal_flushes_last_dirty_answer(self) -> None:
        """Sealing still flushes pending raw answer content before its timer stops."""
        app = SloTUI(session=_build_session())
        async with app.run_test() as pilot:
            block = AssistantStreamBlock()
            assert app.query_one(ChatTranscriptComponent)._transcript_content is not None
            await app.query_one(ChatTranscriptComponent)._transcript_content.mount(block)
            block._answer_text = "# tail"
            block._answer_dirty = True
            block.seal()
            await pilot.pause()
            assert block._last_rendered_answer == "# tail"
            assert block.get_copyable_text() == "tail"
            assert block._flush_timer is None


class TestIncrementalAnswerRendering:
    """Streaming flushes compile a bounded tail; completed truth compiles once (spec 116.a.1)."""

    @pytest.mark.asyncio
    async def test_mounted_stream_compiles_a_bounded_tail_per_flush(self) -> None:
        """A11: forty one-unit flushes each compile at most three units and the stream freezes."""
        recorder = RecordingStreamingMarkdownCompiler()
        app = SloTUI(session=_build_session())
        async with app.run_test() as pilot:
            block = AssistantStreamBlock(markdown_compiler=recorder)
            transcript_content = app.query_one(ChatTranscriptComponent)._transcript_content
            assert transcript_content is not None
            await transcript_content.mount(block)
            for _ in range(40):
                frames_before: int = len(recorder.update_frames)
                block.append_text(delta=STREAM_UNIT)
                await _wait_until(pilot=pilot, predicate=lambda: len(recorder.update_frames) > frames_before)
            answer: str = STREAM_UNIT * 40
            assert block.answer_text == answer
            assert all(frame.compiled_characters <= 3 * len(STREAM_UNIT) for frame in recorder.update_frames)
            assert recorder.update_frames[-1].frozen_characters > 0
            assert (
                block.visible_answer_text == MarkdownContentCompiler.compile(raw_markdown=answer).visible_text
            )

    def test_completed_truth_compiles_in_full_once(self) -> None:
        """A14: set_answer(same) then finalize(same) costs exactly one full compile of the text."""
        recorder = RecordingStreamingMarkdownCompiler()
        block = AssistantStreamBlock(markdown_compiler=recorder)
        text: str = STREAM_UNIT * 3
        for offset in range(0, len(text), STREAM_DELTA_SIZE):
            block.append_text(delta=text[offset : offset + STREAM_DELTA_SIZE])
        block.set_answer(content=text)
        block.finalize(final_text=text)
        assert sum(frame.compiled_characters for frame in recorder.final_frames) == len(text)
        assert block.visible_answer_text == MarkdownContentCompiler.compile(raw_markdown=text).visible_text


class TestIncrementalAnswerJourney:
    """A real prompt run streams an answer whose final view equals a full compile (A16)."""

    @pytest.mark.asyncio
    async def test_streamed_answer_matches_a_full_compile_after_the_run(self) -> None:
        """A16: a FauxChatModel chunk script streams a forward reference plus five units."""
        answer: str = REFERENCE_EXCEPTION_CORPUS["ref_forward"] + "\n\n" + STREAM_UNIT * 5
        chunks: list[AIMessageChunk] = [
            AIMessageChunk(content=[{"type": "text", "text": answer[offset : offset + STREAM_DELTA_SIZE]}])
            for offset in range(0, len(answer), STREAM_DELTA_SIZE)
        ]
        session = SloAgentSession(
            agent=SloAgent(
                llm=FauxChatModel(
                    responses=[FauxChatModel.assistant_message(content=answer)], chunk_scripts=[chunks]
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
                """Return whether no run is in flight and an answer block finished."""
                poller = app._session.channel_poller
                running: bool = app._in_flight_task is not None or (poller is not None and poller.busy)
                blocks: list[AssistantStreamBlock] = list(app.query(selector=AssistantStreamBlock))
                return not running and bool(blocks) and blocks[-1].finalized

            await _wait_until(pilot=pilot, predicate=_session_idle, timeout_seconds=15.0)
            await pilot.pause()
            block: AssistantStreamBlock = list(app.query(selector=AssistantStreamBlock))[-1]
            assert block.finalized is True
            assert (
                block.visible_answer_text == MarkdownContentCompiler.compile(raw_markdown=answer).visible_text
            )
            assert block.visible_answer_text.startswith("See guide now.")
