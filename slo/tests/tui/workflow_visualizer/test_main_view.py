"""Journeys of the mounted visualizer over real history files (spec 124.a.1 §8.1)."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Optional

import pytest
from textual.pilot import Pilot
from textual.dom import DOMNode
from textual.screen import Screen
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Static

from src.agents.slo_agent.history.dao import (
    HISTORY_OBSERVATION_MAX_BYTES,
    HISTORY_OBSERVATION_MAX_EVENTS,
    HistoryObservationWindowDAO,
    SessionHistoryEventDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.orchestrator.task_preview import TASK_SUMMARY_PREFIX
from src.channels.gateway import ChannelGateway
from src.tui.widgets.sub_agent_fleet_panel import FleetSessionList, SubAgentFleetPanel
from src.tui.widgets.sub_agent_fleet_row import PinnedOrchestratorLine, SubAgentFleetRow
from src.tui.workflow_visualizer import app as app_module
from src.tui.workflow_visualizer.app import WorkflowVisualizerApp
from src.tui.workflow_visualizer_loader import (
    WorkflowVisualizerConfigDAO,
    WorkflowVisualizerLoader,
)
from src.tui.workflows.progress_transcript import ProgressTranscript
from tests.tui.authentication._painted_output import painted_widget_strips
from tests.tui._scroll_settle import pump_until
from tests.tui.test_sub_agent_fleet_panel import _LayoutRecordingScreen
from tests.tui.workflow_history_files import (
    PARENT_SESSION_ID,
    WorkflowHistoryFiles,
    build_fleet_entry,
    build_history_event,
)

_SIZE: tuple[int, int] = (100, 30)
"""Terminal of the journeys that do not need another one."""


@pytest.fixture
def history_files(tmp_path: Path) -> WorkflowHistoryFiles:
    """Create the history root of one resolvable, still empty workflow."""
    files: WorkflowHistoryFiles = WorkflowHistoryFiles(root=tmp_path / "history")
    files.session_metadata()
    return files


def _visualizer(
    *,
    files: WorkflowHistoryFiles,
    session_reference: str = PARENT_SESSION_ID,
    follow: bool = False,
    refresh_seconds: float = 1.0,
    store: Optional[FilesystemSessionHistoryStore] = None,
    gateway: Optional[ChannelGateway] = None,
) -> WorkflowVisualizerApp:
    """Build the app over the real loader and store; following is off unless the journey needs it."""
    config: WorkflowVisualizerConfigDAO = WorkflowVisualizerConfigDAO(
        session_reference=session_reference, follow=follow, refresh_seconds=refresh_seconds
    )
    return WorkflowVisualizerApp(
        config=config,
        loader=WorkflowVisualizerLoader(
            config=config, store=store or FilesystemSessionHistoryStore(root=files.root)
        ),
        gateway=gateway,
    )


def _spoken(*, text: str) -> list[dict[str, object]]:
    """Return the captured stream events of one complete assistant answer."""
    return [{"kind": "text_delta", "delta": text}, {"kind": "text_end"}]


def _paragraphs(*, name: str, count: int) -> str:
    """Return an answer of ``count`` separate one-line paragraphs."""
    return "\n\n".join(f"{name} line {number}" for number in range(1, count + 1))


def _ended_history(*, session_id: str, answer: str) -> list[SessionHistoryEventDAO]:
    """Build the history of a session whose only run gave one answer and completed."""
    return [
        build_history_event(session_id=session_id, sequence=1, kind="run_started"),
        build_history_event(
            session_id=session_id, sequence=2, kind="assistant_message", role="assistant", content=answer
        ),
        build_history_event(session_id=session_id, sequence=3, kind="run_completed"),
    ]


def _rows(*, app: WorkflowVisualizerApp) -> list[SubAgentFleetRow]:
    """Return the mounted row widgets in display order."""
    return list(app.query(SubAgentFleetRow))


def _listed_sessions(*, app: WorkflowVisualizerApp) -> list[str]:
    """Return the session of each listed row in display order."""
    return [row.row.key.session_id for row in _rows(app=app)]


def _painted_text(*, app: WorkflowVisualizerApp, selector: str) -> str:
    """Return what one widget shows on screen, without trailing blanks."""
    strips = painted_widget_strips(app=app, widget=app.query_one(selector))
    return "\n".join(strip.text.rstrip() for strip in strips).strip()


def _session_list(*, app: WorkflowVisualizerApp) -> FleetSessionList:
    """Return the focusable list of agents."""
    return app.query_one(FleetSessionList)


def _transcript(*, app: WorkflowVisualizerApp) -> ProgressTranscript:
    """Return the preview's current transcript."""
    return app.query_one("#agent-preview", ProgressTranscript)


def _is_shown_in_pane(*, app: WorkflowVisualizerApp, text: str) -> bool:
    """Return whether the lower pane shows the text on screen right now."""
    return text in _painted_text(app=app, selector="AgentPane")


async def _wait_for_pane(*, pilot: Pilot[None], app: WorkflowVisualizerApp, text: str) -> None:
    """Wait until the lower pane shows the text on screen."""
    await pump_until(pilot=pilot, predicate=lambda: _is_shown_in_pane(app=app, text=text))
    assert _is_shown_in_pane(app=app, text=text), _painted_text(app=app, selector="AgentPane")


async def _wait_for_sessions(*, pilot: Pilot[None], app: WorkflowVisualizerApp, count: int) -> None:
    """Wait until the list shows ``count`` agents."""
    await pump_until(pilot=pilot, predicate=lambda: len(_rows(app=app)) == count)
    assert len(_rows(app=app)) == count


# ---------------------------------------------------------------------------
# The first running app (A1, A12, A16)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lists_every_agent_finished_ones_included(history_files: WorkflowHistoryFiles) -> None:
    """A1: nine agents are listed in the main app's look, orchestrator first, and the list has focus."""
    statuses: dict[str, str] = {
        "11111111-running": "running",
        "22222222-running": "running",
        "33333333-pending": "pending",
        "44444444-completed": "completed",
        "55555555-completed": "completed",
        "66666666-completed": "completed",
        "77777777-failed": "failed",
        "88888888-aborted": "aborted",
    }
    history_files.fleet(
        entries=[
            build_fleet_entry(
                child=child, status=status, preview=f"{TASK_SUMMARY_PREFIX}Review part {child[0]}"
            )
            for child, status in statuses.items()
        ]
    )
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=9)
        await pump_until(pilot=pilot, predicate=lambda: isinstance(app.focused, FleetSessionList))

        painted_rows: list[str] = [
            "".join(strip.text for strip in painted_widget_strips(app=app, widget=row)).strip()
            for row in _rows(app=app)
        ]
        assert painted_rows == [
            "▌◍ running    Orchestrator",
            "◍ running    11111111: Review part 1",
            "◍ running    22222222: Review part 2",
            "· pending    33333333: Review part 3",
            "● completed  44444444: Review part 4",
            "● completed  55555555: Review part 5",
            "● completed  66666666: Review part 6",
            "✕ failed     77777777: Review part 7",
            "✕ aborted    88888888: Review part 8",
        ]
        assert isinstance(app.focused, FleetSessionList)
        assert _painted_text(app=app, selector="#workflow-title") == "Slo · workflow parent-1"
        assert (
            _painted_text(app=app, selector="#workflow-summary")
            == "follow off · 3 running · 1 queued · 3 done · 2 failed"
        )
        assert app.query_one("#workflow-notice").display is False
        footer: str = _painted_text(app=app, selector="#visualizer-footer")
        assert footer == "Enter open and message · i details · d error output · f follow · q quit"
        assert app.theme == "slo-dark"
        assert app.query_one(".workflow-sessions-heading", Static).display is False
        assert not app.query(".-summary")


@pytest.mark.asyncio
async def test_unknown_session_shows_a_notice(history_files: WorkflowHistoryFiles) -> None:
    """A12: an unknown reference is named in the header, nothing is listed, and q still quits."""
    app: WorkflowVisualizerApp = _visualizer(files=history_files, session_reference="nope")

    async with app.run_test(size=_SIZE) as pilot:
        await pump_until(pilot=pilot, predicate=lambda: app.query_one("#workflow-notice").display)

        assert _painted_text(app=app, selector="#workflow-notice") == "unknown session reference: nope"
        assert _painted_text(app=app, selector="#workflow-title") == "Slo · workflow nope"
        assert _rows(app=app) == []
        assert app.is_running

        await pilot.press("q")
        await pump_until(pilot=pilot, predicate=lambda: not app.is_running)

    assert app.return_code == 0


class _HeldHistoryStore(FilesystemSessionHistoryStore):
    """The real store, whose bounded reads wait until the test lets them continue."""

    def __init__(self, *, root: Path) -> None:
        """Start with reads passing through.

        Args:
            root (Path): History root.
        """
        super().__init__(root=root)
        self.may_continue: threading.Event = threading.Event()
        self.may_continue.set()
        self.is_reading: threading.Event = threading.Event()

    async def load_observation_window(
        self,
        *,
        session_id: str,
        max_bytes: int = HISTORY_OBSERVATION_MAX_BYTES,
        max_events: int = HISTORY_OBSERVATION_MAX_EVENTS,
    ) -> HistoryObservationWindowDAO:
        """Report the read, wait off the event loop for permission, then read for real."""
        self.is_reading.set()
        assert await asyncio.to_thread(self.may_continue.wait, timeout=30)
        return await super().load_observation_window(
            session_id=session_id, max_bytes=max_bytes, max_events=max_events
        )


@pytest.mark.asyncio
async def test_quit_during_a_read(history_files: WorkflowHistoryFiles) -> None:
    """A16: quitting while a read is held up ends cleanly; the late result paints nothing."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    store: _HeldHistoryStore = _HeldHistoryStore(root=history_files.root)
    app: WorkflowVisualizerApp = _visualizer(
        files=history_files, store=store, follow=True, refresh_seconds=0.05
    )

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        store.may_continue.clear()
        store.is_reading.clear()
        await pump_until(pilot=pilot, predicate=store.is_reading.is_set)
        assert store.is_reading.is_set()

        await pilot.press("q")
        await pump_until(pilot=pilot, predicate=lambda: not app.is_running)
        store.may_continue.set()

    assert app.return_code == 0
    assert app._exception is None


# ---------------------------------------------------------------------------
# The preview (A2 to A6)
# ---------------------------------------------------------------------------


class CountingHistoryStore(FilesystemSessionHistoryStore):
    """The real store, which also counts the parent's full and bounded history reads."""

    def __init__(self, *, root: Path) -> None:
        """Start counting at zero.

        Args:
            root (Path): History root.
        """
        super().__init__(root=root)
        self.full_reads: int = 0
        self.bounded_reads: int = 0

    async def load_events(self, *, session_id: str) -> list[SessionHistoryEventDAO]:
        """Count one full read, then make it."""
        self.full_reads += 1
        return await super().load_events(session_id=session_id)

    async def load_observation_window(
        self,
        *,
        session_id: str,
        max_bytes: int = HISTORY_OBSERVATION_MAX_BYTES,
        max_events: int = HISTORY_OBSERVATION_MAX_EVENTS,
    ) -> HistoryObservationWindowDAO:
        """Count one bounded read, then make it."""
        self.bounded_reads += 1
        return await super().load_observation_window(
            session_id=session_id, max_bytes=max_bytes, max_events=max_events
        )


async def _assert_no_more_reads(*, pilot: Pilot[None], store: CountingHistoryStore) -> None:
    """Prove that nothing reads the history for many refresh intervals."""
    bounded_reads: int = store.bounded_reads
    await pilot.pause(delay=0.5)
    assert store.bounded_reads == bounded_reads


@pytest.mark.asyncio
async def test_refresh_with_a_new_agent_keeps_the_readers_place(history_files: WorkflowHistoryFiles) -> None:
    """A2: a new agent and a new entry change neither the highlight nor either scroll position."""
    children: list[str] = [f"child-{number:02}" for number in range(1, 15)]
    history_files.fleet(entries=[build_fleet_entry(child=child) for child in children])
    history_files.append_capture(
        child="child-02",
        events=[*_spoken(text=_paragraphs(name="first", count=20)), *_spoken(text="second answer")],
    )
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=15)
        await pilot.press("down", "down")
        await _wait_for_pane(pilot=pilot, app=app, text="second answer")
        await pilot.press("tab", "pageup")
        await pump_until(pilot=pilot, predicate=lambda: not _is_shown_in_pane(app=app, text="second answer"))
        _session_list(app=app).scroll_to(y=1, animate=False)
        await pump_until(pilot=pilot, predicate=lambda: _session_list(app=app).scroll_y == 1)
        rows_before: list[SubAgentFleetRow] = _rows(app=app)
        lines_before: int = len(_transcript(app=app).lines)
        preview_y: float = _transcript(app=app).scroll_y
        assert 0 < preview_y < _transcript(app=app).max_scroll_y

        history_files.fleet(entries=[build_fleet_entry(child=child) for child in [*children, "child-new"]])
        history_files.append_capture(child="child-02", events=_spoken(text="third answer"))
        await pilot.press("r")
        await _wait_for_sessions(pilot=pilot, app=app, count=16)
        await pump_until(pilot=pilot, predicate=lambda: len(_transcript(app=app).lines) > lines_before)
        await pilot.pause()

        assert _rows(app=app)[:-1] == rows_before
        assert _listed_sessions(app=app)[-1] == "child-new"
        assert _session_list(app=app).index == 2
        assert _session_list(app=app).scroll_y == 1
        assert _transcript(app=app).scroll_y == preview_y
        assert isinstance(app.focused, ProgressTranscript)
        await pilot.press("end")
        await _wait_for_pane(pilot=pilot, app=app, text="third answer")


@pytest.mark.asyncio
async def test_preview_follows_the_end(history_files: WorkflowHistoryFiles) -> None:
    """A3: a preview at the end shows each added entry."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    history_files.append_capture(child="child-1", events=_spoken(text=_paragraphs(name="first", count=40)))
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="first line 40")

        history_files.append_capture(child="child-1", events=_spoken(text="second answer"))
        await pilot.press("r")

        await _wait_for_pane(pilot=pilot, app=app, text="second answer")


@pytest.mark.asyncio
async def test_preview_still_follows_the_end_after_the_list_grew(history_files: WorkflowHistoryFiles) -> None:
    """A3: a list that grows takes lines from the preview, but a reader at the end stays there."""
    children: list[str] = ["child-1"]
    history_files.fleet(entries=[build_fleet_entry(child=child) for child in children])
    history_files.append_capture(child="child-1", events=_spoken(text=_paragraphs(name="first", count=40)))
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="first line 40")

        children += ["child-2", "child-3", "child-4"]
        history_files.fleet(entries=[build_fleet_entry(child=child) for child in children])
        await pilot.press("r")
        await _wait_for_sessions(pilot=pilot, app=app, count=5)
        await _wait_for_pane(pilot=pilot, app=app, text="first line 40")

        history_files.append_capture(child="child-1", events=_spoken(text="second answer"))
        await pilot.press("r")
        await _wait_for_pane(pilot=pilot, app=app, text="second answer")


class _RecordingVisualizer(WorkflowVisualizerApp):
    """The real app, which also records style updates and layout requests."""

    CSS_PATH = Path(app_module.__file__).with_name("app.tcss")

    def __init__(self, *, config: WorkflowVisualizerConfigDAO, loader: WorkflowVisualizerLoader) -> None:
        """Start with nothing recorded.

        Args:
            config (WorkflowVisualizerConfigDAO): Visualizer config.
            loader (WorkflowVisualizerLoader): Real loader of the workflow.
        """
        self.styled_nodes: list[DOMNode] = []
        super().__init__(config=config, loader=loader)

    def get_default_screen(self) -> Screen[None]:
        """Use the layout-recording screen as the default screen."""
        return _LayoutRecordingScreen()

    # Keyword-only animate narrows Textual's signature; Textual always passes it by name (dom.py).
    def update_styles(self, node: DOMNode, *, animate: bool = True) -> None:  # type: ignore[override]
        """Record the restyled node, then restyle it natively."""
        self.styled_nodes.append(node)
        super().update_styles(node=node, animate=animate)


@pytest.mark.asyncio
async def test_unchanged_refresh_paints_nothing(history_files: WorkflowHistoryFiles) -> None:
    """A4: reading unchanged files again rewrites no line and restyles or lays out no row."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    history_files.history(
        session_id=PARENT_SESSION_ID, events=_ended_history(session_id=PARENT_SESSION_ID, answer="All done")
    )
    store: CountingHistoryStore = CountingHistoryStore(root=history_files.root)
    config: WorkflowVisualizerConfigDAO = WorkflowVisualizerConfigDAO(
        session_reference=PARENT_SESSION_ID, follow=False
    )
    app: _RecordingVisualizer = _RecordingVisualizer(
        config=config, loader=WorkflowVisualizerLoader(config=config, store=store)
    )

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="All done")
        await _assert_no_more_reads(pilot=pilot, store=store)
        panel: SubAgentFleetPanel = app.query_one(SubAgentFleetPanel)
        lines_before: list[Strip] = list(_transcript(app=app).lines)
        reads_before: int = store.bounded_reads
        layout_widgets: list[Widget] = app.screen.layout_widgets
        app.styled_nodes.clear()
        layout_widgets.clear()

        await pilot.press("r")
        # One read of the group, then one of the previewed orchestrator.
        await pump_until(pilot=pilot, predicate=lambda: store.bounded_reads == reads_before + 2)
        await _assert_no_more_reads(pilot=pilot, store=store)

        assert store.bounded_reads == reads_before + 2
        lines_after: list[Strip] = _transcript(app=app).lines
        assert len(lines_after) == len(lines_before)
        assert all(after is before for after, before in zip(lines_after, lines_before))
        assert [node for node in app.styled_nodes if panel in node.ancestors_with_self] == []
        assert [widget for widget in layout_widgets if panel in widget.ancestors_with_self] == []


@pytest.mark.asyncio
async def test_holding_down_ends_on_the_last_agent(history_files: WorkflowHistoryFiles) -> None:
    """A5: thirty quick steps down without a timer end with the last agent's own transcript."""
    children: list[str] = [f"child-{number:02}" for number in range(1, 31)]
    history_files.fleet(entries=[build_fleet_entry(child=child, status="completed") for child in children])
    for child in children:
        history_files.history(
            session_id=child, events=_ended_history(session_id=child, answer=f"Answer of {child}")
        )
    store: CountingHistoryStore = CountingHistoryStore(root=history_files.root)
    app: WorkflowVisualizerApp = _visualizer(
        files=history_files, store=store, follow=False, refresh_seconds=0.05
    )

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=31)
        await pump_until(pilot=pilot, predicate=lambda: app.focused is _session_list(app=app))
        await pilot.press(*(["down"] * 30))

        await _wait_for_pane(pilot=pilot, app=app, text="Answer of child-30")
        assert _session_list(app=app).index == 30
        assert _painted_text(app=app, selector="AgentPane").count("Answer of") == 1
        await _assert_no_more_reads(pilot=pilot, store=store)


@pytest.mark.asyncio
async def test_preview_never_shows_another_agents_text(history_files: WorkflowHistoryFiles) -> None:
    """A6: from the moment another agent is highlighted, the previous agent's text is gone."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1", status="completed")])
    for session_id in (PARENT_SESSION_ID, "child-1"):
        history_files.history(
            session_id=session_id,
            events=_ended_history(session_id=session_id, answer=f"Answer of {session_id}"),
        )
    store: _HeldHistoryStore = _HeldHistoryStore(root=history_files.root)
    app: WorkflowVisualizerApp = _visualizer(files=history_files, store=store)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of parent-1")
        store.may_continue.clear()
        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="Loading progress…")
        assert _painted_text(app=app, selector="AgentPane").splitlines()[1:] == ["Loading progress…"]

        store.may_continue.set()
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of child-1")
        assert not _is_shown_in_pane(app=app, text="Answer of parent-1")
        assert not _is_shown_in_pane(app=app, text="Loading progress…")

        store.may_continue.clear()
        await pilot.press("up", "down")
        await _wait_for_pane(pilot=pilot, app=app, text="Loading progress…")
        store.may_continue.set()
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of child-1")


# ---------------------------------------------------------------------------
# Following (A7 to A11, A15)
# ---------------------------------------------------------------------------


def _summary(*, app: WorkflowVisualizerApp) -> str:
    """Return the header's follow state and counts as painted."""
    return _painted_text(app=app, selector="#workflow-summary")


async def _wait_for_summary(*, pilot: Pilot[None], app: WorkflowVisualizerApp, text: str) -> None:
    """Wait until the header shows exactly this summary."""
    await pump_until(pilot=pilot, predicate=lambda: _summary(app=app) == text)
    assert _summary(app=app) == text


def _answer_event(*, sequence: int, answer: str) -> SessionHistoryEventDAO:
    """Build one answer of the orchestrator."""
    return build_history_event(
        session_id=PARENT_SESSION_ID,
        sequence=sequence,
        kind="assistant_message",
        role="assistant",
        content=answer,
    )


def _run_event(*, sequence: int, kind: str) -> SessionHistoryEventDAO:
    """Build one event that opens or closes a run of the orchestrator."""
    return build_history_event(session_id=PARENT_SESSION_ID, sequence=sequence, kind=kind)


@pytest.mark.asyncio
async def test_follow_reads_at_the_given_interval(history_files: WorkflowHistoryFiles) -> None:
    """A7: a sub-agent added on disk appears without a key press."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    app: WorkflowVisualizerApp = _visualizer(files=history_files, follow=True, refresh_seconds=0.05)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)

        history_files.fleet(entries=[build_fleet_entry(child="child-1"), build_fleet_entry(child="child-2")])

        await _wait_for_sessions(pilot=pilot, app=app, count=3)
        assert _summary(app=app) == "3 running"


@pytest.mark.asyncio
async def test_f_stops_and_restarts_refreshing(history_files: WorkflowHistoryFiles) -> None:
    """A8: f stops every read and says so; f again shows what changed meanwhile."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    store: CountingHistoryStore = CountingHistoryStore(root=history_files.root)
    app: WorkflowVisualizerApp = _visualizer(
        files=history_files, store=store, follow=True, refresh_seconds=0.05
    )

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await pilot.press("f")
        await _wait_for_summary(pilot=pilot, app=app, text="follow off · 2 running")
        assert app.progress_refresh_text() == "Follow off"
        await pilot.pause(delay=0.2)  # A read that had already begun may still finish.
        history_files.fleet(entries=[build_fleet_entry(child="child-1"), build_fleet_entry(child="child-2")])
        await _assert_no_more_reads(pilot=pilot, store=store)
        assert _listed_sessions(app=app) == [PARENT_SESSION_ID, "child-1"]

        await pilot.press("f")

        await _wait_for_sessions(pilot=pilot, app=app, count=3)
        await _wait_for_summary(pilot=pilot, app=app, text="3 running")
        assert app.progress_refresh_text() == "Refresh every 0.05s"


@pytest.mark.asyncio
async def test_f_reads_at_once_when_it_restarts_refreshing(history_files: WorkflowHistoryFiles) -> None:
    """A8: the change appears with the second f, not only when the interval has passed."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    app: WorkflowVisualizerApp = _visualizer(files=history_files, follow=True, refresh_seconds=3600)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await pilot.press("f")
        history_files.fleet(entries=[build_fleet_entry(child="child-1"), build_fleet_entry(child="child-2")])
        await pilot.press("f")

        await _wait_for_sessions(pilot=pilot, app=app, count=3)


def _start_detached_workflow(*, files: WorkflowHistoryFiles) -> None:
    """Write a detached orchestrator that started one sub-agent and is still running."""
    files.fleet(entries=[build_fleet_entry(child="child-1")])
    files.orchestrator_status(state="running")
    files.history(
        session_id=PARENT_SESSION_ID,
        events=[_run_event(sequence=1, kind="run_started"), _answer_event(sequence=2, answer="Started one")],
    )


def _end_detached_workflow(*, files: WorkflowHistoryFiles) -> None:
    """End the sub-agent first, then the orchestrator with its last answer."""
    files.fleet(entries=[build_fleet_entry(child="child-1", status="failed")])
    files.append_history(
        session_id=PARENT_SESSION_ID,
        events=[
            _answer_event(sequence=3, answer="The last answer"),
            _run_event(sequence=4, kind="run_completed"),
        ],
    )
    files.orchestrator_status(state="completed", exit_code=0)


@pytest.mark.asyncio
async def test_finished_detached_workflow_stops_reading(history_files: WorkflowHistoryFiles) -> None:
    """A9: once every agent ended, the last answer is shown, all rows stay and reading stops."""
    _start_detached_workflow(files=history_files)
    store: CountingHistoryStore = CountingHistoryStore(root=history_files.root)
    app: WorkflowVisualizerApp = _visualizer(
        files=history_files, store=store, follow=True, refresh_seconds=0.05
    )

    async with app.run_test(size=_SIZE, notifications=True) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="Started one")
        await _wait_for_summary(pilot=pilot, app=app, text="2 running")

        _end_detached_workflow(files=history_files)

        await _wait_for_summary(pilot=pilot, app=app, text="finished · 1 done · 1 failed")
        await _wait_for_pane(pilot=pilot, app=app, text="The last answer")
        await pilot.pause(delay=0.2)  # The last read may still be running.
        await _assert_no_more_reads(pilot=pilot, store=store)
        assert _listed_sessions(app=app) == [PARENT_SESSION_ID, "child-1"]
        assert app.progress_refresh_text() == "Finished"

        await pilot.press("f")
        await _assert_no_more_reads(pilot=pilot, store=store)
        assert [notice.message for notice in app._notifications] == [
            "Workflow finished. Press r to read it again."
        ]
        assert _summary(app=app) == "finished · 1 done · 1 failed"


class _LateAnswerStore(CountingHistoryStore):
    """The real store of an orchestrator whose last answer reaches the disk after its end is read."""

    def __init__(self, *, files: WorkflowHistoryFiles) -> None:
        """Wait for the test to say how many reads happen before the answer is on disk.

        Args:
            files (WorkflowHistoryFiles): Files the late answer is written to.
        """
        super().__init__(root=files.root)
        self._files: WorkflowHistoryFiles = files
        self.reads_before_answer: Optional[int] = None
        # Bounded read (1-based count) held open until the gate is set; None holds none.
        self.held_read: Optional[int] = None
        self.held_read_entered: asyncio.Event = asyncio.Event()
        self.held_read_gate: asyncio.Event = asyncio.Event()

    async def load_observation_window(
        self,
        *,
        session_id: str,
        max_bytes: int = HISTORY_OBSERVATION_MAX_BYTES,
        max_events: int = HISTORY_OBSERVATION_MAX_EVENTS,
    ) -> HistoryObservationWindowDAO:
        """Read for real, then write the late answer once enough reads were made without it."""
        if self.bounded_reads + 1 == self.held_read:
            self.held_read_entered.set()
            await self.held_read_gate.wait()
        window: HistoryObservationWindowDAO = await super().load_observation_window(
            session_id=session_id, max_bytes=max_bytes, max_events=max_events
        )
        if self.bounded_reads == self.reads_before_answer:
            self._files.append_history(
                session_id=PARENT_SESSION_ID, events=[_answer_event(sequence=3, answer="The late answer")]
            )
        return window


@pytest.mark.asyncio
async def test_finished_workflow_is_read_once_more(history_files: WorkflowHistoryFiles) -> None:
    """A9: lines written just after the end was reported are still shown, without a timer."""
    _start_detached_workflow(files=history_files)
    store: _LateAnswerStore = _LateAnswerStore(files=history_files)
    app: WorkflowVisualizerApp = _visualizer(files=history_files, store=store, follow=False)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="Started one")
        await _assert_no_more_reads(pilot=pilot, store=store)
        history_files.fleet(entries=[build_fleet_entry(child="child-1", status="completed")])
        history_files.orchestrator_status(state="completed", exit_code=0)
        # The group read that reports the end, and the transcript read of the same refresh.
        store.reads_before_answer = store.bounded_reads + 2

        await pilot.press("r")

        await _wait_for_summary(pilot=pilot, app=app, text="finished · 2 done")
        await _wait_for_pane(pilot=pilot, app=app, text="The late answer")


@pytest.mark.asyncio
async def test_finished_workflow_is_read_once_more_after_a_second_read(
    history_files: WorkflowHistoryFiles,
) -> None:
    """A9: the end noticed on the second read of one drain still gets the one last read."""
    _start_detached_workflow(files=history_files)
    store: _LateAnswerStore = _LateAnswerStore(files=history_files)
    app: WorkflowVisualizerApp = _visualizer(files=history_files, store=store, follow=False)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="Started one")
        await _assert_no_more_reads(pilot=pilot, store=store)
        # Hold the first read at its transcript read, so a second r is only queued behind it.
        store.held_read = store.bounded_reads + 2
        await pilot.press("r")
        await pump_until(pilot=pilot, predicate=store.held_read_entered.is_set)
        assert store.held_read_entered.is_set()
        await pilot.press("r")
        history_files.fleet(entries=[build_fleet_entry(child="child-1", status="completed")])
        history_files.orchestrator_status(state="completed", exit_code=0)
        # The second read's group read reports the end; its transcript read still misses the answer.
        store.reads_before_answer = store.bounded_reads + 3

        store.held_read_gate.set()

        await _wait_for_summary(pilot=pilot, app=app, text="finished · 2 done")
        await _wait_for_pane(pilot=pilot, app=app, text="The late answer")


@pytest.mark.asyncio
async def test_r_resumes_a_finished_workflow(history_files: WorkflowHistoryFiles) -> None:
    """A10: when an agent runs again, r notices it and following goes on by itself."""
    _start_detached_workflow(files=history_files)
    _end_detached_workflow(files=history_files)
    store: CountingHistoryStore = CountingHistoryStore(root=history_files.root)
    app: WorkflowVisualizerApp = _visualizer(
        files=history_files, store=store, follow=True, refresh_seconds=0.05
    )

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_summary(pilot=pilot, app=app, text="finished · 1 done · 1 failed")
        await pilot.pause(delay=0.2)  # The last read may still be running.
        history_files.orchestrator_status(state="running")
        await _assert_no_more_reads(pilot=pilot, store=store)

        await pilot.press("r")
        await _wait_for_summary(pilot=pilot, app=app, text="1 running · 1 failed")
        history_files.fleet(
            entries=[build_fleet_entry(child="child-1", status="failed"), build_fleet_entry(child="child-2")]
        )

        await _wait_for_sessions(pilot=pilot, app=app, count=3)


@pytest.mark.asyncio
async def test_attached_workflow_keeps_reading_after_a_turn(history_files: WorkflowHistoryFiles) -> None:
    """A11: a chat's turn may end, but the window keeps reading and previews the next turn."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1", status="completed")])
    history_files.history(
        session_id=PARENT_SESSION_ID,
        events=[
            _run_event(sequence=1, kind="run_started"),
            _answer_event(sequence=2, answer="First turn"),
            _run_event(sequence=3, kind="run_completed"),
        ],
    )
    store: CountingHistoryStore = CountingHistoryStore(root=history_files.root)
    app: WorkflowVisualizerApp = _visualizer(
        files=history_files, store=store, follow=True, refresh_seconds=0.05
    )

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="First turn")
        await _wait_for_summary(pilot=pilot, app=app, text="2 done")
        reads_after_the_turn: int = store.bounded_reads
        await pump_until(pilot=pilot, predicate=lambda: store.bounded_reads > reads_after_the_turn + 4)
        assert store.bounded_reads > reads_after_the_turn + 4

        history_files.append_history(
            session_id=PARENT_SESSION_ID,
            events=[
                _run_event(sequence=4, kind="run_started"),
                _answer_event(sequence=5, answer="Second turn"),
            ],
        )

        await _wait_for_pane(pilot=pilot, app=app, text="Second turn")
        await _wait_for_summary(pilot=pilot, app=app, text="1 running · 1 done")


@pytest.mark.asyncio
async def test_later_reads_are_bounded(history_files: WorkflowHistoryFiles) -> None:
    """A15: a session opened by name is read in full once; every refresh is bounded."""
    history_files.session_metadata(session_name="parser review")
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    history_files.history(
        session_id=PARENT_SESSION_ID, events=_ended_history(session_id=PARENT_SESSION_ID, answer="All done")
    )
    store: CountingHistoryStore = CountingHistoryStore(root=history_files.root)
    app: WorkflowVisualizerApp = _visualizer(
        files=history_files,
        store=store,
        session_reference="parser review",
        follow=True,
        refresh_seconds=0.05,
    )

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await pump_until(pilot=pilot, predicate=lambda: store.bounded_reads > 6)

        assert store.bounded_reads > 6
        assert store.full_reads == 1
        assert _painted_text(app=app, selector="#workflow-title") == "Slo · workflow parent-1"


# ---------------------------------------------------------------------------
# Unreadable workflows (A13, A14)
# ---------------------------------------------------------------------------

_UNREADABLE_NOTICE: str = "Workflow group unavailable; retrying on the next refresh."
"""The loader's notice for files that cannot be read now."""


async def _wait_for_notice(*, pilot: Pilot[None], app: WorkflowVisualizerApp, text: str) -> None:
    """Wait until the header's second row shows this notice; an empty text means it is hidden."""

    def _shown_notice() -> str:
        """Return the painted notice, or nothing while its row is hidden."""
        is_visible: bool = app.query_one("#workflow-notice").display
        return _painted_text(app=app, selector="#workflow-notice") if is_visible else ""

    await pump_until(pilot=pilot, predicate=lambda: _shown_notice() == text)
    assert _shown_notice() == text


@pytest.mark.asyncio
async def test_unreadable_workflow_keeps_good_rows(history_files: WorkflowHistoryFiles) -> None:
    """A13: a damaged fleet file keeps rows, highlight and preview under a notice until it is repaired."""
    history_files.fleet(
        entries=[build_fleet_entry(child="child-1"), build_fleet_entry(child="child-2", status="completed")]
    )
    history_files.append_capture(child="child-1", events=_spoken(text="Still working"))
    fleet_path: Path = history_files.root / PARENT_SESSION_ID / "fleet.json"
    readable: bytes = fleet_path.read_bytes()
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=3)
        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="Still working")
        rows_before: list[SubAgentFleetRow] = _rows(app=app)

        fleet_path.write_bytes(b"{damaged")
        await pilot.press("r")
        await _wait_for_notice(pilot=pilot, app=app, text=_UNREADABLE_NOTICE)
        assert _rows(app=app) == rows_before
        assert _session_list(app=app).index == 1
        assert _is_shown_in_pane(app=app, text="Still working")
        assert _summary(app=app) == "follow off · 2 running · 1 done"

        fleet_path.write_bytes(readable)
        await pilot.press("r")
        await _wait_for_notice(pilot=pilot, app=app, text="")
        assert _rows(app=app) == rows_before
        assert _session_list(app=app).index == 1


@pytest.mark.asyncio
async def test_damaged_history_recovers_with_the_bounded_read(history_files: WorkflowHistoryFiles) -> None:
    """A14: one damaged history line empties the first view; the next, bounded read lists the agents."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    history_path: Path = history_files.history(
        session_id=PARENT_SESSION_ID, events=_ended_history(session_id=PARENT_SESSION_ID, answer="All done")
    )
    history_path.write_bytes(b"{damaged\n" + history_path.read_bytes())
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _wait_for_notice(pilot=pilot, app=app, text=_UNREADABLE_NOTICE)
        assert _rows(app=app) == []
        assert _painted_text(app=app, selector="#workflow-title") == "Slo · workflow parent-1"

        await pilot.press("r")

        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await _wait_for_notice(pilot=pilot, app=app, text="")
        await pump_until(pilot=pilot, predicate=lambda: app.focused is _session_list(app=app))
        assert app.focused is _session_list(app=app)


# ---------------------------------------------------------------------------
# Layout (design screen 9)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_last_agent_stays_visible_below_the_pinned_orchestrator(
    history_files: WorkflowHistoryFiles,
) -> None:
    """In 80x24 the line that repeats a scrolled-out orchestrator never covers the highlighted row."""
    children: list[str] = [f"child-{number:02}" for number in range(1, 21)]
    history_files.fleet(entries=[build_fleet_entry(child=child) for child in children])
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=(80, 24)) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=21)
        await pump_until(pilot=pilot, predicate=lambda: app.focused is _session_list(app=app))
        await pilot.press(*(["down"] * 20))
        await pump_until(pilot=pilot, predicate=lambda: app.query_one(PinnedOrchestratorLine).display)
        await pilot.pause()

        painted_panel: list[str] = _painted_text(app=app, selector="SubAgentFleetPanel").splitlines()
        assert painted_panel[0].endswith("running    Orchestrator")
        assert painted_panel[-1].lstrip().startswith("▌◍ running    child-20")
