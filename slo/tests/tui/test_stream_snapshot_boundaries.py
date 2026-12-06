"""Pre-mutation snapshot transport at real mounted stream-widget boundaries."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from textual.app import App, ComposeResult
from textual.message import Message
from textual.pilot import Pilot
from textual.widget import Widget

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.tui.app import SloTUI
from src.tui.components.chat_transcript.component import ChatTranscriptComponent
from src.tui.theme import SLO_DEFAULT_THEME
from src.tui.widgets.assistant_stream_block import AssistantStreamBlock, FollowSnapshotDAO
from src.tui.widgets.assistant_stream_thinking_block import AssistantStreamThinkingBlock
from src.tui.widgets.markdown_content_compiler import MarkdownContentCompiler
from tests.tui.streaming_markdown_corpus import (
    EQUIVALENCE_CORPUS,
    REFERENCE_EXCEPTION_CORPUS,
    RecordingStreamingMarkdownCompiler,
)

_FORWARD_REFERENCE_USE: str = "See [guide][g] now.\n\nMore text.\n\n"
"""First flushed step of ``ref_forward``: freezes the paragraph that uses the undefined label."""


class SnapshotApp(App[None]):
    """Record delivered notifications without replacing the widgets' render path."""

    def __init__(self, *, block: AssistantStreamBlock | AssistantStreamThinkingBlock) -> None:
        """Borrow one real block and collect its exact messages for this mount."""
        super().__init__()
        self.block = block
        self.messages: list[AssistantStreamBlock.Rendered] = []
        self.register_theme(SLO_DEFAULT_THEME)
        self.theme = SLO_DEFAULT_THEME.name

    def compose(self) -> ComposeResult:
        """Mount the stream widget with no component message consumer."""
        yield self.block

    def on_assistant_stream_block_rendered(self, message: AssistantStreamBlock.Rendered) -> None:
        """Retain the actual queued message, not a reconstructed snapshot."""
        self.messages.append(message)


@pytest.mark.parametrize("terminal", ["abort", "fail"])
@pytest.mark.parametrize("pending", [False, True])
async def test_terminal_warning_captures_once_before_any_render(terminal: str, pending: bool) -> None:
    """Warning-only and dirty-answer terminal updates share one pre-mutation capture."""
    snapshot = FollowSnapshotDAO(was_following=True, transcript_version=7, viewport_revision=9)
    observations: list[tuple[str, bool]] = []

    def capture() -> FollowSnapshotDAO:
        """Observe the visible body and warning at the supplied owner boundary."""
        observations.append((block.visible_answer_text, block._terminal_note.display))
        return snapshot

    block = AssistantStreamBlock(follow_snapshot=capture)
    app = SnapshotApp(block=block)
    async with app.run_test() as pilot:
        if pending:
            block.append_text(delta="pending answer")
        if terminal == "abort":
            block.mark_aborted()
        else:
            block.mark_failed(error_message="test failure")
        assert observations == [("", False)]
        assert block.visible_answer_text == ("pending answer" if pending else "")
        assert block.terminal_note_text == ("(aborted)" if terminal == "abort" else "(error: test failure)")
        await pilot.pause()
        assert len(app.messages) == 1
        assert app.messages[0].snapshot is snapshot
        assert app.messages[0].source is block
        assert block._flush_timer is None


async def test_thinking_expansion_captures_before_visibility_and_transports_identity() -> None:
    """A direct expansion is a layout mutation even when no new text is dirty."""
    snapshot = FollowSnapshotDAO(was_following=False, transcript_version=2, viewport_revision=4)
    observations: list[bool] = []

    def capture() -> FollowSnapshotDAO:
        """Record visible state before the requested visibility change."""
        observations.append(block._body.display)
        return snapshot

    block = AssistantStreamThinkingBlock(follow_snapshot=capture)
    block.set_thinking(content="reasoning")
    app = SnapshotApp(block=block)
    async with app.run_test() as pilot:
        block.set_expanded(expanded=False)
        assert observations == [True]
        assert not block._body.display
        await pilot.pause()
        assert len(app.messages) == 1
        assert app.messages[0].snapshot is snapshot
        assert app.messages[0].source is block


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("terminal", [False, True])
async def test_stream_flush_transports_exact_pre_mutation_snapshot(thinking: bool, terminal: bool) -> None:
    """Both timer and terminal flushes capture the old visible buffer exactly once."""
    snapshot = FollowSnapshotDAO(was_following=True, transcript_version=2, viewport_revision=3)
    observations: list[str] = []
    visible: Callable[[], str]

    def capture() -> FollowSnapshotDAO:
        """Observe the old painted buffer through the explicit borrowed callback."""
        observations.append(visible())
        return snapshot

    block: AssistantStreamBlock | AssistantStreamThinkingBlock
    if thinking:
        block = AssistantStreamThinkingBlock(follow_snapshot=capture)
        visible = lambda: block.get_copyable_text()
    else:
        block = AssistantStreamBlock(follow_snapshot=capture)
        visible = lambda: block.visible_answer_text if isinstance(block, AssistantStreamBlock) else ""
    app = SnapshotApp(block=block)
    async with app.run_test() as pilot:
        if isinstance(block, AssistantStreamBlock):
            block.append_text(delta="first")
            block.append_text(delta=" second")
        else:
            block.append_thinking(delta="first")
            block.append_thinking(delta=" second")
        if terminal:
            block.seal()
        # Pilot idle is not a timer barrier. Wait for the actual Rendered message
        # from the 30 Hz flush, retaining the exact once/before/identity assertions.
        async with asyncio.timeout(2):
            while not app.messages:
                await pilot.pause(delay=0.01)
        assert observations == [""]
        assert "first" in block.get_copyable_text()
        assert len(app.messages) == 1
        assert app.messages[0].snapshot is snapshot
        assert app.messages[0].source is block


def _build_session() -> SloAgentSession:
    """Build a deterministic SloTUI session; FauxChatModel is the only model boundary."""
    return SloAgentSession(
        agent=SloAgent(llm=FauxChatModel(responses=[AIMessage(content="unused")])),
        workdir=Path(".").resolve(),
        session_id=str(uuid4()),
    )


def _record_rendered(*, rendered: list[AssistantStreamBlock.Rendered]) -> Callable[[Message], None]:
    """Return a ``run_test`` message hook keeping each delivered ``Rendered`` once, despite bubbling."""

    def observe(message: Message) -> None:
        """Retain the actual queued ``Rendered`` object the first time Textual handles it."""
        if isinstance(message, AssistantStreamBlock.Rendered) and not any(
            seen is message for seen in rendered
        ):
            rendered.append(message)

    return observe


def _rendered_from(*, rendered: list[AssistantStreamBlock.Rendered], block: Widget) -> int:
    """Count the distinct ``Rendered`` messages posted by ``block``."""
    return sum(1 for message in rendered if message.source is block)


async def _wait_for_rendered(
    *, pilot: Pilot[None], rendered: list[AssistantStreamBlock.Rendered], block: Widget, count: int
) -> None:
    """Wait (bounded) until ``block`` has posted ``count`` distinct ``Rendered`` messages."""
    async with asyncio.timeout(2):
        while _rendered_from(rendered=rendered, block=block) < count:
            await pilot.pause(delay=0.01)


def _transcript_follow_capture(
    *, app: SloTUI, captures: list[str], visible: Callable[[], str]
) -> Callable[[], FollowSnapshotDAO]:
    """Wrap the transcript's own follow reader, recording the painted text before each mutation."""
    read_follow = app.query_one(ChatTranscriptComponent)._widget_follow_reader()

    def capture() -> FollowSnapshotDAO:
        """Record the painted text before mutation, then delegate to the transcript."""
        captures.append(visible())
        return read_follow()

    return capture


async def _mount_in_transcript(*, app: SloTUI, block: Widget) -> None:
    """Mount ``block`` into ``ChatTranscriptComponent._transcript_content``."""
    transcript_content = app.query_one(ChatTranscriptComponent)._transcript_content
    assert transcript_content is not None
    await transcript_content.mount(block)


async def _mount_answer_block(
    *, app: SloTUI, captures: list[str], recorder: RecordingStreamingMarkdownCompiler
) -> AssistantStreamBlock:
    """Mount one recording answer block whose captures record its painted answer."""
    block = AssistantStreamBlock(
        follow_snapshot=_transcript_follow_capture(
            app=app, captures=captures, visible=lambda: block.visible_answer_text
        ),
        markdown_compiler=recorder,
    )
    await _mount_in_transcript(app=app, block=block)
    return block


async def _stream_forward_reference_in_two_flushes(
    *, pilot: Pilot[None], rendered: list[AssistantStreamBlock.Rendered], block: AssistantStreamBlock
) -> None:
    """Stream ``ref_forward`` as two timer-flushed steps; the first freezes the undefined use."""
    source: str = REFERENCE_EXCEPTION_CORPUS["ref_forward"]
    block.append_text(delta=_FORWARD_REFERENCE_USE)
    await _wait_for_rendered(pilot=pilot, rendered=rendered, block=block, count=1)
    block.append_text(delta=source[len(_FORWARD_REFERENCE_USE) :])
    await _wait_for_rendered(pilot=pilot, rendered=rendered, block=block, count=2)


async def test_settled_seal_repairs_a_forward_reference_with_one_render() -> None:
    """A12: sealing a flushed answer repairs the frozen forward reference with one capture and render."""
    source: str = REFERENCE_EXCEPTION_CORPUS["ref_forward"]
    recorder = RecordingStreamingMarkdownCompiler()
    rendered: list[AssistantStreamBlock.Rendered] = []
    captures: list[str] = []
    app = SloTUI(session=_build_session())
    async with app.run_test(message_hook=_record_rendered(rendered=rendered)) as pilot:
        block = await _mount_answer_block(app=app, captures=captures, recorder=recorder)
        await _stream_forward_reference_in_two_flushes(pilot=pilot, rendered=rendered, block=block)
        assert block.visible_answer_text.startswith("See [guide][g] now.")
        captures_before: int = len(captures)
        block.seal()
        await pilot.pause()
        await pilot.pause()
        assert _rendered_from(rendered=rendered, block=block) == 3
        assert len(captures) == captures_before + 1
        assert captures[-1].startswith("See [guide][g] now.")
        assert block.visible_answer_text == MarkdownContentCompiler.compile(raw_markdown=source).visible_text
        assert block.visible_answer_text.startswith("See guide now.")


async def test_settled_seal_without_change_posts_nothing() -> None:
    """A13: sealing a flushed answer whose full compile is already shown captures and posts nothing."""
    recorder = RecordingStreamingMarkdownCompiler()
    rendered: list[AssistantStreamBlock.Rendered] = []
    captures: list[str] = []
    app = SloTUI(session=_build_session())
    async with app.run_test(message_hook=_record_rendered(rendered=rendered)) as pilot:
        block = await _mount_answer_block(app=app, captures=captures, recorder=recorder)
        block.append_text(delta=EQUIVALENCE_CORPUS["paragraphs"])
        await _wait_for_rendered(pilot=pilot, rendered=rendered, block=block, count=1)
        captures_before: int = len(captures)
        block.seal()
        await pilot.pause()
        await pilot.pause()
        assert _rendered_from(rendered=rendered, block=block) == 1
        assert len(captures) == captures_before
        assert len(recorder.final_frames) == 1
        assert block.finalized is True


async def test_failure_reconciles_the_streamed_answer() -> None:
    """A15: failing a flushed forward-reference answer renders the full compile once with the note."""
    source: str = REFERENCE_EXCEPTION_CORPUS["ref_forward"]
    recorder = RecordingStreamingMarkdownCompiler()
    rendered: list[AssistantStreamBlock.Rendered] = []
    captures: list[str] = []
    app = SloTUI(session=_build_session())
    async with app.run_test(message_hook=_record_rendered(rendered=rendered)) as pilot:
        block = await _mount_answer_block(app=app, captures=captures, recorder=recorder)
        await _stream_forward_reference_in_two_flushes(pilot=pilot, rendered=rendered, block=block)
        block.mark_failed(error_message="x")
        await pilot.pause()
        await pilot.pause()
        assert _rendered_from(rendered=rendered, block=block) == 3
        assert block.visible_answer_text == MarkdownContentCompiler.compile(raw_markdown=source).visible_text
        assert block.terminal_note_text == "(error: x)"
        assert block._terminal_note.display is True


async def test_settled_thinking_seal_repairs_a_forward_reference_with_one_render() -> None:
    """116.a.2 A5: sealing flushed thinking repairs the frozen forward reference with one capture and render."""
    rendered: list[AssistantStreamBlock.Rendered] = []
    captures: list[str] = []
    app = SloTUI(session=_build_session())
    async with app.run_test(message_hook=_record_rendered(rendered=rendered)) as pilot:
        block = AssistantStreamThinkingBlock(
            follow_snapshot=_transcript_follow_capture(
                app=app, captures=captures, visible=lambda: block.visible_thinking_text
            )
        )
        await _mount_in_transcript(app=app, block=block)
        block.append_thinking(delta="See [guide][g] now.\n\nMore text.\n\nNext para.")
        await _wait_for_rendered(pilot=pilot, rendered=rendered, block=block, count=1)
        block.append_thinking(delta="\n\n[g]: https://e.test\n\nAnd [g] again.")
        await _wait_for_rendered(pilot=pilot, rendered=rendered, block=block, count=2)
        assert block.visible_thinking_text.startswith("See [guide][g] now.")
        captures_before: int = len(captures)
        block.seal()
        await pilot.pause()
        await pilot.pause()
        assert _rendered_from(rendered=rendered, block=block) == 3
        assert len(captures) == captures_before + 1
        assert captures[-1].startswith("See [guide][g] now.")
        assert block.visible_thinking_text.startswith("See guide now.")
        assert (
            block.visible_thinking_text
            == MarkdownContentCompiler.compile(raw_markdown=block.thinking_text).visible_text
        )
