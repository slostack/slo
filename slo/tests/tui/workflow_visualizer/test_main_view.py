"""Journeys of the mounted visualizer over real history files (spec 124.a.1 §8.1)."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Optional

import pytest
from textual.pilot import Pilot
from textual.widgets import Static

from src.agents.slo_agent.history.dao import (
    HISTORY_OBSERVATION_MAX_BYTES,
    HISTORY_OBSERVATION_MAX_EVENTS,
    HistoryObservationWindowDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.orchestrator.task_preview import TASK_SUMMARY_PREFIX
from src.tui.widgets.sub_agent_fleet_panel import FleetSessionList
from src.tui.widgets.sub_agent_fleet_row import SubAgentFleetRow
from src.tui.workflow_visualizer.app import WorkflowVisualizerApp
from src.tui.workflow_visualizer_loader import (
    HeadlessWorkflowVisualizerConfigDAO,
    WorkflowVisualizerLoader,
)
from tests.tui.authentication._painted_output import painted_widget_strips
from tests.tui._scroll_settle import pump_until
from tests.tui.workflow_history_files import (
    PARENT_SESSION_ID,
    WorkflowHistoryFiles,
    build_fleet_entry,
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
) -> WorkflowVisualizerApp:
    """Build the app over the real loader and store; following is off unless the journey needs it."""
    config: HeadlessWorkflowVisualizerConfigDAO = HeadlessWorkflowVisualizerConfigDAO(
        session_reference=session_reference, follow=follow, refresh_seconds=refresh_seconds
    )
    return WorkflowVisualizerApp(
        config=config,
        loader=WorkflowVisualizerLoader(
            config=config, store=store or FilesystemSessionHistoryStore(root=files.root)
        ),
    )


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
        assert _painted_text(app=app, selector="#visualizer-footer") == "f follow · q quit"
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


@pytest.mark.asyncio
async def test_enter_opens_nothing_yet(history_files: WorkflowHistoryFiles) -> None:
    """A16: Enter on a row opens no dialog and reports nothing; the list keeps focus."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE, notifications=True) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await pump_until(pilot=pilot, predicate=lambda: isinstance(app.focused, FleetSessionList))

        await pilot.press("down", "enter")
        await pilot.pause()

        assert len(app.screen_stack) == 1
        assert list(app._notifications) == []
        assert isinstance(app.focused, FleetSessionList)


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
