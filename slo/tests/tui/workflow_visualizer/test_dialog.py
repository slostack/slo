"""Journeys through the shared progress dialog, opened from the visualizer (spec 124.a.3 §8.1)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Optional

import pytest
from textual.geometry import Region
from textual.pilot import Pilot
from textual.screen import ModalScreen
from textual.widgets import Button

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.tui.components.workflow_progress.adapters.workflow_progress import PROGRESS_DIALOG_CONFLICT_NOTICE
from src.tui.widgets.sub_agent_fleet_panel import FleetSessionList
from src.tui.workflow_visualizer.app import WorkflowVisualizerApp
from src.tui.workflows.dao import WorkflowSessionKeyDAO
from src.tui.workflows.session_progress_screen import SessionProgressScreen
from tests.tui._scroll_settle import pump_until
from tests.tui.authentication._painted_output import painted_widget_strips
from tests.tui.workflow_history_files import (
    PARENT_SESSION_ID,
    WorkflowHistoryFiles,
    build_fleet_entry,
)
from tests.tui.workflow_visualizer.test_main_view import (
    _UNREADABLE_NOTICE,
    _end_detached_workflow,
    _ended_history,
    _listed_sessions,
    _rows,
    _session_list,
    _spoken,
    _start_detached_workflow,
    _visualizer,
    _wait_for_notice,
    _wait_for_pane,
    _wait_for_sessions,
    history_files,  # noqa: F401 — pytest finds the shared fixture through this module
)

DIALOG_SIZE: tuple[int, int] = (100, 36)
"""Terminal of design screen 3a."""

NEW_RUN_ID: str = "11112222-3333-4444-8555-666677778888"
"""Run that replaces the first one of the same orchestrator."""


def queue_path(*, files: WorkflowHistoryFiles) -> Path:
    """Return the queue file of the test workflow; its directory does not exist until a queue opens."""
    return files.root.parent / "channels" / "channels.db"


def build_app(
    *,
    files: WorkflowHistoryFiles,
    follow: bool = False,
    refresh_seconds: float = 1.0,
    store: Optional[FilesystemSessionHistoryStore] = None,
) -> WorkflowVisualizerApp:
    """Build the visualizer with a queue of its own that nothing has opened yet."""
    return _visualizer(
        files=files,
        follow=follow,
        refresh_seconds=refresh_seconds,
        store=store,
        gateway=ChannelGateway(repository=ChannelRepository(db_path=queue_path(files=files))),
    )


class _HeldFirstReadStore(FilesystemSessionHistoryStore):
    """The real store, whose first group read waits until the test lets it go."""

    def __init__(self, *, root: Path) -> None:
        """Start with the first read neither entered nor released.

        Args:
            root (Path): History root.
        """
        super().__init__(root=root)
        self.first_read_entered: asyncio.Event = asyncio.Event()
        self.first_read_released: asyncio.Event = asyncio.Event()

    async def resolve_session_reference(self, *, reference: str) -> str:
        """Hold the first resolution, which every group read starts with, then resolve for real."""
        if not self.first_read_entered.is_set():
            self.first_read_entered.set()
            await self.first_read_released.wait()
        return await super().resolve_session_reference(reference=reference)


def agent_key(*, session_id: str) -> WorkflowSessionKeyDAO:
    """Return the row key of one agent of the test workflow."""
    return WorkflowSessionKeyDAO(orchestrator_session_id=PARENT_SESSION_ID, session_id=session_id)


def painted_dialog_text(*, app: WorkflowVisualizerApp, selector: str) -> str:
    """Return what one widget of the open dialog shows, on one line; nothing without a dialog."""
    if not isinstance(app.screen, SessionProgressScreen) or not app.screen.query(selector):
        return ""
    strips = painted_widget_strips(app=app, widget=app.screen.query_one(selector))
    return " ".join(" ".join(strip.text for strip in strips).split())


async def wait_for_dialog_text(
    *, pilot: Pilot[None], app: WorkflowVisualizerApp, selector: str, text: str
) -> None:
    """Wait until one widget of the open dialog shows the text on screen."""

    def _is_shown() -> bool:
        return text in painted_dialog_text(app=app, selector=selector)

    await pump_until(pilot=pilot, predicate=_is_shown, max_cycles=100)
    assert _is_shown(), painted_dialog_text(app=app, selector=selector)


async def wait_for_dialog(
    *, pilot: Pilot[None], app: WorkflowVisualizerApp, session_id: str, transcript: str
) -> SessionProgressScreen:
    """Wait until this agent's dialog is open and shows its transcript, then return the dialog."""
    await wait_for_dialog_text(pilot=pilot, app=app, selector="#session-log", text=transcript)
    assert isinstance(app.screen, SessionProgressScreen)
    assert app.screen.key == agent_key(session_id=session_id)
    return app.screen


async def wait_for_list_focus(*, pilot: Pilot[None], app: WorkflowVisualizerApp) -> None:
    """Wait until no dialog is open and the list has the focus."""

    def _is_focused() -> bool:
        return len(app.screen_stack) == 1 and isinstance(app.focused, FleetSessionList)

    await pump_until(pilot=pilot, predicate=_is_focused)
    assert _is_focused(), (app.screen_stack, app.focused)


def write_two_agents(*, files: WorkflowHistoryFiles) -> None:
    """Write an orchestrator and one running sub-agent, each with its own answer."""
    files.fleet(entries=[build_fleet_entry(child="child-1")])
    files.history(
        session_id=PARENT_SESSION_ID,
        events=_ended_history(session_id=PARENT_SESSION_ID, answer="Answer of parent-1"),
    )
    files.append_capture(child="child-1", events=_spoken(text="Answer of child-1"))


# ---------------------------------------------------------------------------
# Opening (A1 to A3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enter_opens_the_shared_dialog(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A1: Enter opens the highlighted agent's dialog, for the orchestrator and for a sub-agent."""
    write_two_agents(files=history_files)
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await wait_for_list_focus(pilot=pilot, app=app)

        await pilot.press("enter")
        await wait_for_dialog(
            pilot=pilot, app=app, session_id=PARENT_SESSION_ID, transcript="Answer of parent-1"
        )
        await pilot.press("escape")
        await wait_for_list_focus(pilot=pilot, app=app)

        await pilot.press("down", "enter")
        await wait_for_dialog(pilot=pilot, app=app, session_id="child-1", transcript="Answer of child-1")


@pytest.mark.asyncio
async def test_enter_right_after_the_first_focus_opens_the_orchestrator(
    history_files: WorkflowHistoryFiles,  # noqa: F811
) -> None:
    """A1: nothing has the focus before the first rows; the list gets it with a highlighted row.

    So an Enter pressed the instant the list is focused never does nothing.
    """
    write_two_agents(files=history_files)
    store: _HeldFirstReadStore = _HeldFirstReadStore(root=history_files.root)
    app: WorkflowVisualizerApp = build_app(files=history_files, store=store)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await pump_until(pilot=pilot, predicate=store.first_read_entered.is_set)
        assert store.first_read_entered.is_set()
        assert app.focused is None, app.focused
        await pilot.press("enter")  # Nothing is listed yet, so nothing opens.
        assert len(app.screen_stack) == 1

        store.first_read_released.set()
        await pump_until(pilot=pilot, predicate=lambda: isinstance(app.focused, FleetSessionList))
        assert isinstance(app.focused, FleetSessionList)
        assert _session_list(app=app).highlighted_child is not None

        await pilot.press("enter")
        await wait_for_dialog(
            pilot=pilot, app=app, session_id=PARENT_SESSION_ID, transcript="Answer of parent-1"
        )


@pytest.mark.asyncio
async def test_click_opens_the_shared_dialog(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A2: a click opens the clicked row's dialog and highlights that row."""
    write_two_agents(files=history_files)
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await wait_for_list_focus(pilot=pilot, app=app)

        for index, session_id in enumerate((PARENT_SESSION_ID, "child-1")):
            await pilot.click(_rows(app=app)[index])
            await wait_for_dialog(
                pilot=pilot, app=app, session_id=session_id, transcript=f"Answer of {session_id}"
            )
            assert _session_list(app=app).index == index
            await pilot.press("escape")
            await wait_for_list_focus(pilot=pilot, app=app)


@pytest.mark.asyncio
async def test_finished_agents_can_be_opened(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A3: without following, every ended agent of a finished workflow still opens with its transcript."""
    statuses: dict[str, str] = {"child-1": "completed", "child-2": "failed", "child-3": "aborted"}
    history_files.fleet(
        entries=[build_fleet_entry(child=child, status=status) for child, status in statuses.items()]
    )
    history_files.orchestrator_status(state="completed", exit_code=0)
    for session_id in (PARENT_SESSION_ID, *statuses):
        history_files.history(
            session_id=session_id,
            events=_ended_history(session_id=session_id, answer=f"Answer of {session_id}"),
        )
    app: WorkflowVisualizerApp = build_app(files=history_files, follow=False)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=4)
        await wait_for_list_focus(pilot=pilot, app=app)

        for child in statuses:
            await pilot.press("down", "enter")
            await wait_for_dialog(pilot=pilot, app=app, session_id=child, transcript=f"Answer of {child}")
            await pilot.press("escape")
            await wait_for_list_focus(pilot=pilot, app=app)

        assert _listed_sessions(app=app) == [PARENT_SESSION_ID, *statuses]


# ---------------------------------------------------------------------------
# Using and closing (A4 to A6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ctrl_f_toggles_full_screen(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A4: Ctrl+F covers the whole terminal, Ctrl+F again returns the box to its old size."""
    write_two_agents(files=history_files)
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await wait_for_list_focus(pilot=pilot, app=app)
        await pilot.press("enter")
        dialog: SessionProgressScreen = await wait_for_dialog(
            pilot=pilot, app=app, session_id=PARENT_SESSION_ID, transcript="Answer of parent-1"
        )
        normal_region: Region = dialog.query_one("#progress-box").region
        assert normal_region != app.screen.region

        for expected_region in (app.screen.region, normal_region):
            await pilot.press("ctrl+f")
            await pump_until(
                pilot=pilot,
                predicate=lambda: dialog.query_one("#progress-box").region == expected_region,
            )
            assert dialog.query_one("#progress-box").region == expected_region
            await wait_for_dialog(
                pilot=pilot, app=app, session_id=PARENT_SESSION_ID, transcript="Answer of parent-1"
            )


async def _press_escape(pilot: Pilot[None]) -> None:
    """Close the dialog from the keyboard."""
    await pilot.press("escape")


async def _click_minimize(pilot: Pilot[None]) -> None:
    """Close the dialog with its button."""
    assert await pilot.click("#minimize")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    argnames="close_dialog", argvalues=[_press_escape, _click_minimize], ids=["escape", "minimize"]
)
async def test_closing_returns_to_the_list_and_preview(
    history_files: WorkflowHistoryFiles,  # noqa: F811
    close_dialog: Callable[[Pilot[None]], Awaitable[None]],
) -> None:
    """A5: closing gives the list its focus back and reads the previewed agent again without a timer."""
    write_two_agents(files=history_files)
    app: WorkflowVisualizerApp = build_app(files=history_files, follow=False)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of parent-1")
        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of child-1")
        assert app._coordinator is not None
        assert app._coordinator.select(key=agent_key(session_id=PARENT_SESSION_ID))
        await wait_for_dialog(
            pilot=pilot, app=app, session_id=PARENT_SESSION_ID, transcript="Answer of parent-1"
        )
        history_files.append_capture(child="child-1", events=_spoken(text="Written meanwhile"))

        await close_dialog(pilot)

        await wait_for_list_focus(pilot=pilot, app=app)
        assert _session_list(app=app).index == 1
        await _wait_for_pane(pilot=pilot, app=app, text="Written meanwhile")


@pytest.mark.asyncio
async def test_abort_stays_disabled(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A6: the shared dialog shows its abort button, but no agent can be aborted from here."""
    write_two_agents(files=history_files)
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await wait_for_list_focus(pilot=pilot, app=app)

        for key_presses, session_id in ((["enter"], PARENT_SESSION_ID), (["down", "enter"], "child-1")):
            await pilot.press(*key_presses)
            dialog: SessionProgressScreen = await wait_for_dialog(
                pilot=pilot, app=app, session_id=session_id, transcript=f"Answer of {session_id}"
            )
            assert dialog.query_one("#abort-child", Button).disabled
            await pilot.click("#abort-child")
            await pilot.pause()
            assert app.screen is dialog
            assert len(app.screen_stack) == 2
            await pilot.press("escape")
            await wait_for_list_focus(pilot=pilot, app=app)


# ---------------------------------------------------------------------------
# What changes behind an open dialog (A7 to A9)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    argnames=("follow", "refresh_seconds", "open_text", "text_after_end"),
    argvalues=[
        (True, 0.5, "Refresh every 0.5s", None),
        (False, 1.0, "Follow off", None),
        (True, 0.05, "Refresh every 0.05s", "Finished"),
    ],
    ids=["follow", "no-follow", "finishes-while-open"],
)
async def test_status_line_names_the_real_refresh(
    history_files: WorkflowHistoryFiles,  # noqa: F811
    follow: bool,
    refresh_seconds: float,
    open_text: str,
    text_after_end: Optional[str],
) -> None:
    """A7: the dialog names this window's interval, that it is off, or that the workflow finished."""
    _start_detached_workflow(files=history_files)
    app: WorkflowVisualizerApp = build_app(
        files=history_files, follow=follow, refresh_seconds=refresh_seconds
    )

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await wait_for_list_focus(pilot=pilot, app=app)
        await pilot.press("enter")
        await wait_for_dialog(pilot=pilot, app=app, session_id=PARENT_SESSION_ID, transcript="Started one")
        await wait_for_dialog_text(
            pilot=pilot, app=app, selector="#session-state", text=f"running · {open_text} · Updated"
        )

        if text_after_end is not None:
            _end_detached_workflow(files=history_files)
            await wait_for_dialog_text(
                pilot=pilot, app=app, selector="#session-state", text=f"completed · {text_after_end} · "
            )
            assert open_text not in painted_dialog_text(app=app, selector="#session-state")


@pytest.mark.asyncio
async def test_new_run_closes_the_dialog(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A8: a row that now names another run closes its dialog, says so, and the preview goes on."""
    write_two_agents(files=history_files)
    app: WorkflowVisualizerApp = build_app(files=history_files, follow=True, refresh_seconds=0.05)

    async with app.run_test(size=DIALOG_SIZE, notifications=True) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await wait_for_list_focus(pilot=pilot, app=app)
        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of child-1")
        assert app._coordinator is not None
        assert app._coordinator.select(key=agent_key(session_id=PARENT_SESSION_ID))
        await wait_for_dialog(
            pilot=pilot, app=app, session_id=PARENT_SESSION_ID, transcript="Answer of parent-1"
        )

        history_files.fleet(entries=[build_fleet_entry(child="child-1")], run_id=NEW_RUN_ID)

        await wait_for_list_focus(pilot=pilot, app=app)
        assert [notice.message for notice in app._notifications] == [
            f"Session execution changed; select {PARENT_SESSION_ID} again."
        ]
        history_files.append_capture(child="child-1", events=_spoken(text="Still previewed"))
        await _wait_for_pane(pilot=pilot, app=app, text="Still previewed")


@pytest.mark.asyncio
async def test_dialog_survives_unreadable_files(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A9: damaged files put a notice in the header behind the dialog; the dialog keeps its text."""
    write_two_agents(files=history_files)
    fleet_path: Path = history_files.root / PARENT_SESSION_ID / "fleet.json"
    app: WorkflowVisualizerApp = build_app(files=history_files, follow=True, refresh_seconds=0.05)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_sessions(pilot=pilot, app=app, count=2)
        await wait_for_list_focus(pilot=pilot, app=app)
        await pilot.press("down", "enter")
        dialog: SessionProgressScreen = await wait_for_dialog(
            pilot=pilot, app=app, session_id="child-1", transcript="Answer of child-1"
        )

        fleet_path.write_bytes(b"{damaged")
        await pump_until(pilot=pilot, predicate=lambda: app.query_one("#workflow-notice").display)

        assert app.query_one("#workflow-notice").display
        assert app.screen is dialog
        assert "Answer of child-1" in painted_dialog_text(app=app, selector="#session-log")
        await pilot.press("escape")
        await wait_for_list_focus(pilot=pilot, app=app)
        await _wait_for_notice(pilot=pilot, app=app, text=_UNREADABLE_NOTICE)


@pytest.mark.asyncio
async def test_another_modal_blocks_the_dialog(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A9: behind an unrelated modal nothing opens, a notice says why, and the preview goes on."""
    write_two_agents(files=history_files)
    app: WorkflowVisualizerApp = build_app(files=history_files, follow=True, refresh_seconds=0.05)

    async with app.run_test(size=DIALOG_SIZE, notifications=True) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of parent-1")
        modal: ModalScreen[None] = ModalScreen()
        await app.push_screen(screen=modal)

        assert app._coordinator is not None
        assert app._coordinator.select(key=agent_key(session_id="child-1")) is False
        await pilot.pause()

        assert app.screen_stack[1:] == [modal]
        assert [notice.message for notice in app._notifications] == [PROGRESS_DIALOG_CONFLICT_NOTICE]
        modal.dismiss()
        history_files.history(
            session_id=PARENT_SESSION_ID,
            events=_ended_history(session_id=PARENT_SESSION_ID, answer="Written later"),
        )
        await _wait_for_pane(pilot=pilot, app=app, text="Written later")
