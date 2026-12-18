"""Sidebar live transcript acceptance: the sidebar shows its session as it happens.

Journeys drive the real ``SloTUI`` with Pilot, the real shared progress modal, a real
``SloAgentSession`` and real JSONL history under ``tmp_path``. Only the model provider is
doubled; ``GatedFauxChatModel`` can hold or fail between chunks. State is observed, never slept for.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import pytest
from langchain_core.messages import AIMessageChunk
from rich.console import Console
from textual.app import App, ComposeResult
from textual.widgets import RichLog, Static

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.slo_agent.history.transcript import TranscriptEntryDAO
from src.tui.components.chat_transcript.component import ChatTranscriptComponent
from src.tui.widgets.sub_agent_fleet_panel import SubAgentFleetPanel
from src.tui.workflows.session_progress_screen import SessionProgressScreen
from src.tui.workflows.transcript_renderer import WorkflowTranscriptRenderer
from src.tui.theme import SLO_DEFAULT_THEME
from tests.conftest import GatedFauxChatModel
from tests.tui.authentication._painted_output import wait_for_condition
from tests.tui.test_sidebar_discussion import (
    PRIMARY_ID,
    SUBJECT,
    SidebarWorld,
    sidebar_world,
    terminal_and_started,
)

if TYPE_CHECKING:
    from src.tui.sidebar.transcript_pane import SidebarTranscriptPane

THOUGHT: str = "Let me weigh the three options carefully."
ANSWER: str = "Option two is the best fit."


def thinking_then_text(*, thought: str, text: str) -> list[AIMessageChunk]:
    """Script one response as a thinking chunk followed by a text chunk."""
    return [
        AIMessageChunk(content=[{"type": "thinking", "thinking": thought}]),
        AIMessageChunk(content=[{"type": "text", "text": text}]),
    ]


def scripted(
    *,
    scripts: Sequence[list[AIMessageChunk]],
    pause: Optional[asyncio.Event] = None,
    fail_with: Optional[str] = None,
) -> GatedFauxChatModel:
    """Return a provider streaming ``scripts`` that may hold or fail after its first chunk."""
    release: asyncio.Event = asyncio.Event()
    release.set()
    return GatedFauxChatModel(
        responses=[FauxChatModel.assistant_message(content="unused") for _ in scripts],
        chunk_scripts=scripts,
        first_call_release=release,
        pause_after_first_chunk=pause,
        fail_after_first_chunk=fail_with,
    )


def make_pane(
    *, entries: list[TranscriptEntryDAO], clock: Optional[object] = None
) -> "SidebarTranscriptPane":
    """Build one pane over fixed history; imported late so earlier journeys fail on behaviour."""
    from src.tui.sidebar.transcript_pane import SidebarTranscriptPane

    if clock is None:
        return SidebarTranscriptPane(history_reader=entries_reader(entries=entries))
    return SidebarTranscriptPane(history_reader=entries_reader(entries=entries), activity_clock=clock)  # type: ignore[arg-type]


def painted(*, screen: SessionProgressScreen) -> str:
    """Return the text the user can see on the modal right now."""
    return "\n".join(strip.text for strip in screen._compositor.render_strips())


async def open_sidebar(*, world: SidebarWorld, subject: str = SUBJECT) -> SessionProgressScreen:
    """Start ``/sidebar`` and return its modal."""
    await world.submit(line=f"/sidebar {subject}")
    await world.wait(description="sidebar modal", predicate=lambda: world.progress_screen() is not None)
    return world.progress_screen()  # type: ignore[return-value]


async def test_thinking_appears_before_the_answer(tmp_path: Path) -> None:
    """A1: thinking is on screen while the model is held, before any answer."""
    pause: asyncio.Event = asyncio.Event()
    model = scripted(scripts=[thinking_then_text(thought=THOUGHT, text=ANSWER)], pause=pause)
    async with sidebar_world(tmp_path=tmp_path, models=[model]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(
                description="thinking painted while the model is held",
                predicate=lambda: THOUGHT in painted(screen=screen),
            )
            assert ANSWER not in painted(screen=screen)
        finally:
            pause.set()
        await world.wait(
            description="answer painted after release", predicate=lambda: ANSWER in painted(screen=screen)
        )
        text: str = painted(screen=screen)
        assert text.index(THOUGHT) < text.index(ANSWER)
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


async def test_reopened_sidebar_keeps_thinking(tmp_path: Path) -> None:
    """A2: ending and reopening shows the same thinking, answer and order, with no model call."""
    model = scripted(scripts=[thinking_then_text(thought=THOUGHT, text=ANSWER)])
    async with sidebar_world(tmp_path=tmp_path, models=[model]) as world:
        screen = await open_sidebar(world=world)
        key = screen.key
        await world.wait(description="answer painted", predicate=lambda: ANSWER in painted(screen=screen))
        await world.wait(
            description="first turn stored",
            predicate=lambda: world.completed_runs(session_id=key.session_id) == 1,
        )
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        panel: SubAgentFleetPanel = world.app.query_one(SubAgentFleetPanel)
        await world.wait(
            description="stored row listed",
            predicate=lambda: any(
                item.row.key == key and item.row.status == "completed" for item in panel._rows
            ),
        )
        calls: int = len(model.provider_calls)
        panel.post_message(SubAgentFleetPanel.SessionSelected(key=key))
        await world.wait(description="history opened", predicate=lambda: world.progress_screen() is not None)
        history: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
        await world.wait(
            description="thinking and answer painted",
            predicate=lambda: THOUGHT in painted(screen=history) and ANSWER in painted(screen=history),
        )
        text: str = painted(screen=history)
        assert text.index(THOUGHT) < text.index(ANSWER)
        assert len(model.provider_calls) == calls, "reopening never calls the model"


INVOKE_TEXT: str = '<invoke name="bash"><parameter name="command">ls</parameter></invoke>'


async def test_invoke_text_is_never_hidden(tmp_path: Path) -> None:
    """A3: ``<invoke>`` text is visible in the sidebar and in a workflow row."""
    answer: str = f"I will run {INVOKE_TEXT} now."
    model = scripted(scripts=[[AIMessageChunk(content=[{"type": "text", "text": answer}])]])
    async with sidebar_world(tmp_path=tmp_path, models=[model]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(
            description="invoke text painted",
            predicate=lambda: "I will run" in painted(screen=screen) and "now." in painted(screen=screen),
        )
        text: str = painted(screen=screen)
        assert '<invoke name="bash">' in text
        assert 'name="command">ls</parameter>' in text
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
    assert await rendered_by_workflow_row(answer=answer) == answer.replace("\n", " ")


class _RowLogApp(App[None]):
    """Hold one RichLog the way a workflow row does."""

    def compose(self) -> ComposeResult:
        """Yield the log."""
        yield RichLog(min_width=1, wrap=True, markup=False, id="log")


async def rendered_by_workflow_row(*, answer: str) -> str:
    """Render one assistant entry through the workflow renderer and return its painted text."""
    app = _RowLogApp()
    async with app.run_test(size=(160, 20)) as pilot:
        log: RichLog = app.query_one("#log", RichLog)
        WorkflowTranscriptRenderer.write_entry(
            log=log, entry=TranscriptEntryDAO(kind="assistant", answer=answer)
        )
        await pilot.pause()
        await pilot.pause()
        lines: list[str] = [strip.text.strip() for strip in log.lines]
    return " ".join(line for line in lines if line and not line.startswith(("◀", "─")))


class _PaneApp(App[None]):  # noqa: D101
    """Mount one pane without the production app."""

    def __init__(self, *, pane: SidebarTranscriptPane) -> None:
        """Borrow the pane for this one run."""
        super().__init__()
        self.pane = pane
        self.register_theme(SLO_DEFAULT_THEME)
        self.theme = SLO_DEFAULT_THEME.name

    def compose(self) -> ComposeResult:
        """Yield the pane."""
        yield self.pane


class FakeClock:
    """Injected clock the test advances by hand."""

    def __init__(self) -> None:
        """Start at zero."""
        self.now: float = 0.0

    def __call__(self) -> float:
        """Return the current fake time."""
        return self.now


def entries_reader(*, entries: list[TranscriptEntryDAO]):  # type: ignore[no-untyped-def]
    """Return a history reader over fixed entries."""

    async def read() -> list[TranscriptEntryDAO]:
        """Return the fixed entries."""
        return entries

    return read


async def test_activity_line_changes_without_events(tmp_path: Path) -> None:
    """A4: a thinking block without text still shows ``Thinking…`` and the clock moves the line."""
    clock = FakeClock()
    pane = make_pane(entries=[], clock=clock)
    app = _PaneApp(pane=pane)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_for_condition(pilot=pilot, predicate=lambda: pane.is_open, description="pane opened")
        await pane.begin_turn(text="question")
        await pane.present_event(event=AgentStreamEventDAO(kind="thinking_start", block_id="b1"))

        def line_text() -> str:
            """Return what the activity line shows."""
            return str(pane.query_one("#sidebar-activity").render())

        assert "Thinking…" in line_text()
        assert "0 s" in line_text()
        clock.now = 7.0
        await wait_for_condition(
            pilot=pilot, predicate=lambda: "7 s" in line_text(), description="elapsed time advances"
        )
        assert "Thinking…" in line_text()
        await pane.end_turn(outcome=_completed(), failure_already_shown=False)
        assert not pane.query_one("#sidebar-activity").display


def _completed():  # type: ignore[no-untyped-def]
    """Return a completed outcome."""
    from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO

    return TurnOutcomeDAO(status="completed", final_text="done")


async def test_failed_turn_shows_its_reason(tmp_path: Path) -> None:
    """A5: an unrecoverable failure keeps the partial answer, shows the reason and accepts the next question."""
    failures_left: list[int] = [10_000]

    class _FailsWhileBudgetLasts(GatedFauxChatModel):
        """Streams one chunk, then fails, until the test empties the failure budget."""

        def bind_tools(self, tools, *, tool_choice=None, **kwargs):  # type: ignore[no-untyped-def, override]
            """Return a clone of this class that shares the failure budget."""
            clone = _FailsWhileBudgetLasts(
                responses=list(self.queue),
                chunk_scripts=list(self.chunk_queue),
                first_call_release=self.first_call_release,
                provider_calls=self.provider_calls,
            )
            clone.bound_tools = list(tools)
            clone.provider_calls = self.provider_calls
            return clone

        async def _hold_or_fail_between_chunks(self) -> None:
            """Fail while the budget lasts."""
            if failures_left[0] > 0:
                failures_left[0] -= 1
                raise ValueError("the provider dropped the stream")

    release: asyncio.Event = asyncio.Event()
    release.set()
    scripts = [
        *[
            [AIMessageChunk(content=[{"type": "text", "text": "Partial answer so far."}]), _tail("lost")]
            for _attempt in range(3)
        ],
        [AIMessageChunk(content=[{"type": "text", "text": "Second try works."}])],
    ]
    model = _FailsWhileBudgetLasts(  # type: ignore[call-arg]
        responses=[FauxChatModel.assistant_message(content="unused") for _ in scripts],
        chunk_scripts=scripts,
        first_call_release=release,
    )
    async with sidebar_world(tmp_path=tmp_path, models=[model]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(
            description="reason painted",
            predicate=lambda: "(could not recover automatically)" in painted(screen=screen),
        )
        assert "Partial answer so far." in painted(screen=screen)
        await world.wait(description="turn over", predicate=lambda: _can_ask(screen=screen))
        assert painted(screen=screen).count("(could not recover automatically)") == 1
        assert "Sidebar answer failed." not in world.notices()
        assert len(model.provider_calls) == 3, "the first try and the session's two recoveries"
        assert "Second try works." not in painted(screen=screen)
        failures_left[0] = 0
        editor = screen.query_one("#sidebar-editor")
        editor.load_text("Try again?")  # type: ignore[attr-defined]
        editor.focus()
        await world.pilot.press("enter")
        await world.wait(
            description="second answer painted",
            predicate=lambda: "Second try works." in painted(screen=screen),
        )
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


def _tail(text: str) -> AIMessageChunk:
    """Return a text chunk the failing stream never delivers."""
    return AIMessageChunk(content=[{"type": "text", "text": text}])


def _can_ask(*, screen: SessionProgressScreen) -> bool:
    """Return whether the last snapshot lets the operator ask again."""
    return screen._snapshot is not None and screen._snapshot.sidebar_phase == "ready"


async def test_early_events_are_held_not_dropped(tmp_path: Path) -> None:
    """A6: events that arrive before the pane mounts are shown once, in order, after history."""
    older = [TranscriptEntryDAO(kind="user", content="older question")]
    pane = make_pane(entries=older)
    await pane.begin_turn(text="live question")
    for event in (
        AgentStreamEventDAO(kind="thinking_start", block_id="t"),
        AgentStreamEventDAO(kind="thinking_delta", block_id="t", delta="early thought"),
        AgentStreamEventDAO(kind="thinking_end", block_id="t", content="early thought"),
        AgentStreamEventDAO(kind="text_start", block_id="a"),
        AgentStreamEventDAO(kind="text_delta", block_id="a", delta="early answer"),
        AgentStreamEventDAO(kind="text_end", block_id="a", content="early answer"),
    ):
        await pane.present_event(event=event)
    app = _PaneApp(pane=pane)
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_for_condition(
            pilot=pilot, predicate=lambda: "early answer" in pane.transcript_text(), description="held shown"
        )
        text: str = pane.transcript_text()
        assert [
            text.count(part) for part in ("older question", "live question", "early thought", "early answer")
        ] == [1, 1, 1, 1]
        positions = [
            text.index(part) for part in ("older question", "live question", "early thought", "early answer")
        ]
        assert positions == sorted(positions)


async def test_both_sessions_stream_without_blocking_input(tmp_path: Path) -> None:
    """A7: with both models held mid-answer, typing, resizing and scrolling all take effect."""
    primary_pause: asyncio.Event = asyncio.Event()
    sidebar_pause: asyncio.Event = asyncio.Event()
    primary = scripted(
        scripts=[thinking_then_text(thought="primary thought", text="Primary answer.")], pause=primary_pause
    )
    long_thought: str = "\n\n".join([*(f"point {index}" for index in range(80)), THOUGHT])
    sidebar = scripted(scripts=[thinking_then_text(thought=long_thought, text=ANSWER)], pause=sidebar_pause)
    async with sidebar_world(tmp_path=tmp_path, models=[primary, sidebar]) as world:
        try:
            await world.submit(line="keep streaming please")
            await world.wait(
                description="primary run started and held",
                predicate=lambda: terminal_and_started(world=world, session_id=PRIMARY_ID) == (0, 1),
            )
            screen = await open_sidebar(world=world)
            await world.wait(
                description="sidebar thinking painted", predicate=lambda: THOUGHT in painted(screen=screen)
            )
            editor = screen.query_one("#sidebar-editor")
            editor.focus()
            await world.pilot.press("h", "i")
            assert editor.text == "hi"  # type: ignore[attr-defined]
            for width, height in ((70, 24), (120, 40)):
                await world.pilot.resize_terminal(width, height)
                await world.pilot.pause()
            assert world.progress_screen() is screen
            pane = screen.query_one("#sidebar-transcript-pane")
            scroller = pane.query_one("#transcript-scroll")
            await world.wait(
                description="taller than the pane and following the end",
                predicate=lambda: scroller.scroll_y > 0,
            )
            scroller.focus()
            await world.pilot.press("home")
            await world.wait(description="scrolled to the top", predicate=lambda: scroller.scroll_y == 0)
            assert world.session.is_running
            assert ANSWER not in painted(screen=screen)
            await world.pilot.press("end")
            await world.wait(description="back at the end", predicate=lambda: scroller.scroll_y > 0)
        finally:
            primary_pause.set()
            sidebar_pause.set()
        await world.wait(
            description="sidebar answer painted", predicate=lambda: ANSWER in painted(screen=screen)
        )
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


async def test_streaming_does_not_redraw_earlier_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A8: one more chunk in a 50-turn transcript renders no earlier block again."""
    entries: list[TranscriptEntryDAO] = []
    for index in range(50):
        entries.append(TranscriptEntryDAO(kind="user", content=f"question {index}"))
        entries.append(TranscriptEntryDAO(kind="assistant", answer=f"answer {index}"))
    pane = make_pane(entries=entries)
    app = _PaneApp(pane=pane)
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_for_condition(pilot=pilot, predicate=lambda: pane.is_open, description="pane opened")
        await pane.begin_turn(text="live question")
        await pane.present_event(event=AgentStreamEventDAO(kind="text_start", block_id="a"))
        await pane.present_event(event=AgentStreamEventDAO(kind="text_delta", block_id="a", delta="first "))
        await pilot.pause()
        before = list(pane.query("AssistantStreamBlock, UserMessageBlock"))
        updated: list[Static] = []
        update = Static.update

        def record_update(widget: Static, *args: object, **kwargs: object) -> None:
            """Record which widget was painted, then paint it."""
            updated.append(widget)
            update(widget, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Static, "update", record_update)
        await pane.present_event(event=AgentStreamEventDAO(kind="text_delta", block_id="a", delta="second"))
        await wait_for_condition(
            pilot=pilot, predicate=lambda: bool(updated), description="the live block painted"
        )
        await wait_for_condition(
            pilot=pilot,
            predicate=lambda: "first second" in pane.transcript_text(),
            description="chunk shown",
        )
        painted_blocks = {block for widget in updated for block in before if block in widget.ancestors}
        assert painted_blocks == {before[-1]}, "only the live answer is painted"
        after = list(pane.query("AssistantStreamBlock, UserMessageBlock"))
        assert len(after) == len(before)
        assert all(old is new for old, new in zip(before, after)), "earlier blocks are never rebuilt"
        assert all(block.is_mounted for block in before)
        assert "first second" in pane.transcript_text()


async def test_an_older_status_never_replaces_a_newer_one(tmp_path: Path) -> None:
    """A late read of an earlier sidebar state cannot undo the status the owner just told the view."""
    model = scripted(scripts=[[AIMessageChunk(content=[{"type": "text", "text": "Done."}])]])
    async with sidebar_world(tmp_path=tmp_path, models=[model]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="ready to ask", predicate=lambda: _can_ask(screen=screen))
        newest = screen._snapshot
        assert newest is not None and newest.sidebar_serial > 0
        older = newest.model_copy(
            update={"sidebar_serial": newest.sidebar_serial - 1, "sidebar_phase": "answering"}
        )
        screen.apply_snapshot(snapshot=older)
        assert screen._snapshot is newest
        assert screen.sidebar_phase == "ready"


async def test_a_turn_that_ends_while_history_loads_is_shown_once(tmp_path: Path) -> None:
    """A turn begun after the view opened arrives live, so stored history never repeats it."""
    model = scripted(
        scripts=[[AIMessageChunk(content=[{"type": "text", "text": text}])] for text in ("First.", "Second.")]
    )
    async with sidebar_world(tmp_path=tmp_path, models=[model]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="first answer stored", predicate=lambda: _can_ask(screen=screen))
        view = world.app.sidebar_view_for(key=screen.key)
        assert view is not None and view.history_reader is not None
        editor = screen.query_one("#sidebar-editor")
        editor.load_text("More?")  # type: ignore[attr-defined]
        editor.focus()
        await world.pilot.press("enter")
        await world.wait(
            description="second turn stored",
            predicate=lambda: world.completed_runs(session_id=screen.key.session_id) == 2,
        )
        entries = await view.history_reader()
        assert [entry.answer for entry in entries if entry.kind == "assistant"] == ["First."]


async def test_a_paint_failure_never_reaches_the_model_stream() -> None:
    """A transcript that is already closing refuses paints; the caller's stream goes on."""
    pane = make_pane(entries=[])
    app = _PaneApp(pane=pane)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_for_condition(pilot=pilot, predicate=lambda: pane.is_open, description="pane opened")
        await pane.begin_turn(text="question")
        await pane.query_one(ChatTranscriptComponent).close()
        await pane.present_event(event=AgentStreamEventDAO(kind="text_delta", block_id="a", delta="late"))
        await pane.end_turn(outcome=_completed(), failure_already_shown=False)
        assert not pane.query_one("#sidebar-activity").display


async def test_a_broken_stored_entry_does_not_hold_live_events_forever() -> None:
    """Live events still show when the stored transcript cannot be painted."""
    pane = make_pane(entries=[object()])  # type: ignore[list-item]
    app = _PaneApp(pane=pane)
    async with app.run_test(size=(100, 30)) as pilot:
        await pane.begin_turn(text="live question")
        await wait_for_condition(
            pilot=pilot, predicate=lambda: "live question" in pane.transcript_text(), description="live shown"
        )


async def test_unreadable_history_says_it_is_unavailable() -> None:
    """A failed read of the stored log is told to the reader, not shown as an empty transcript."""
    from src.tui.sidebar.transcript_pane import SidebarTranscriptPane

    async def read() -> list[TranscriptEntryDAO]:
        """Fail as a corrupt or forbidden log does."""
        raise OSError("log cannot be read")

    pane = SidebarTranscriptPane(history_reader=read)
    app = _PaneApp(pane=pane)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_for_condition(pilot=pilot, predicate=lambda: pane.is_open, description="pane opened")
        await pilot.pause()
        text: str = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
        assert "history unavailable" in text


async def test_copy_and_expand_keys_act_on_the_sidebar(tmp_path: Path) -> None:
    """With the local editor focused, copy takes the sidebar's transcript and ctrl+o folds its blocks."""
    model = scripted(scripts=[thinking_then_text(thought=THOUGHT, text=ANSWER)])
    async with sidebar_world(tmp_path=tmp_path, models=[model]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="answer painted", predicate=lambda: ANSWER in painted(screen=screen))
        await world.wait(description="ready to ask", predicate=lambda: _can_ask(screen=screen))
        await world.pilot.press("ctrl+shift+c")
        await world.wait(
            description="sidebar transcript copied", predicate=lambda: ANSWER in world.app.clipboard
        )
        await world.pilot.press("ctrl+o", "ctrl+o")
        await world.wait(
            description="thinking folded", predicate=lambda: THOUGHT not in painted(screen=screen)
        )
