"""Error output and details in the lower pane, over real history files (spec 124.a.2 §9)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest
from textual.pilot import Pilot

from src.agents.slo_agent.history.transcript import TranscriptEntryDAO
from src.tui.workflow_visualizer.app import WorkflowVisualizerApp
from src.tui.workflow_visualizer.dao import (
    AgentDetailsDAO,
    AgentErrorOutputDAO,
    AgentFactDAO,
    AgentPaneView,
)
from src.tui.workflow_visualizer.widgets.agent_pane import AgentPane
from src.tui.workflows.dao import SessionProgressSnapshotDAO, WorkflowSessionKeyDAO
from src.tui.workflows.progress_transcript import ProgressTranscript
from tests.tui._scroll_settle import pump_until
from tests.tui.workflow_history_files import PARENT_SESSION_ID, WorkflowHistoryFiles
from tests.tui.workflow_visualizer.test_main_view import (
    _is_shown_in_pane,
    _painted_text,
    _transcript,
    _visualizer,
    _wait_for_pane,
)

_SIZE: tuple[int, int] = (100, 24)
"""Terminal of design screens 5 and 6."""


@pytest.fixture
def history_files(tmp_path: Path) -> WorkflowHistoryFiles:
    """Create the history root of one resolvable, still empty workflow."""
    files: WorkflowHistoryFiles = WorkflowHistoryFiles(root=tmp_path / "history")
    files.session_metadata()
    return files


def _numbered_lines(*, name: str, count: int) -> tuple[str, ...]:
    """Return ``count`` lines that name their owner."""
    return tuple(f"{name} line {number}" for number in range(1, count + 1))


def _pane_lines(*, app: WorkflowVisualizerApp) -> list[str]:
    """Return what the lower pane shows on screen, below its rule."""
    return _painted_text(app=app, selector="AgentPane").splitlines()[1:]


# ---------------------------------------------------------------------------
# The pane by itself (U2)
# ---------------------------------------------------------------------------

_AGENT_A: WorkflowSessionKeyDAO = WorkflowSessionKeyDAO(
    orchestrator_session_id=PARENT_SESSION_ID, session_id="aaaaaaaa-1"
)
_AGENT_B: WorkflowSessionKeyDAO = WorkflowSessionKeyDAO(
    orchestrator_session_id=PARENT_SESSION_ID, session_id="bbbbbbbb-1"
)


def _pane_without_a_workflow(*, files: WorkflowHistoryFiles) -> WorkflowVisualizerApp:
    """Build the app for a session that does not exist, so only the test feeds its pane."""
    return _visualizer(files=files, session_reference="nope")


def _progress(*, key: WorkflowSessionKeyDAO, name: str, revision: str = "r1") -> SessionProgressSnapshotDAO:
    """Build progress that is longer than the pane is high."""
    return SessionProgressSnapshotDAO(
        key=key,
        entries=tuple(
            TranscriptEntryDAO(kind="tool", tool_name="grep", output=line)
            for line in _numbered_lines(name=name, count=30)
        ),
        revision=revision,
        source_generation="capture:1",
        availability="available",
        observed_at=datetime(2026, 12, 28, tzinfo=timezone.utc).isoformat(),
        task_text="Audit the parser",
        task_text_complete=True,
        status="running",
    )


@pytest.mark.asyncio
async def test_pane_ignores_what_belongs_to_another_agent(history_files: WorkflowHistoryFiles) -> None:
    """U2: a late result of agent A never appears under agent B, in either view."""
    app: WorkflowVisualizerApp = _pane_without_a_workflow(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        pane: AgentPane = app.query_one(AgentPane)
        pane.show_agent(key=_AGENT_A)
        pane.show(view="error_output")
        pane.apply_error_output(error_output=AgentErrorOutputDAO(key=_AGENT_A, lines=("boom of A",)))
        await _wait_for_pane(pilot=pilot, app=app, text="boom of A")

        pane.show_agent(key=_AGENT_B)
        pane.apply_error_output(error_output=AgentErrorOutputDAO(key=_AGENT_A, lines=("late A",)))
        await pilot.pause()
        assert _pane_lines(app=app) == ["Error output · bbbbbbbb"]

        pane.show(view="details")
        pane.apply_details(
            details=AgentDetailsDAO(key=_AGENT_A, facts=(AgentFactDAO(label="Reason", value="late A"),))
        )
        await pilot.pause()
        assert _pane_lines(app=app) == ["Details · bbbbbbbb"]
        assert (pane.agent_key, pane.view) == (_AGENT_B, "details")


@pytest.mark.asyncio
async def test_pane_ignores_what_belongs_to_a_hidden_view(history_files: WorkflowHistoryFiles) -> None:
    """U2: error output that arrives after its view was left is not painted when it returns."""
    app: WorkflowVisualizerApp = _pane_without_a_workflow(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        pane: AgentPane = app.query_one(AgentPane)
        pane.show_agent(key=_AGENT_A)
        pane.show(view="details")
        pane.apply_error_output(error_output=AgentErrorOutputDAO(key=_AGENT_A, lines=("late",)))
        pane.toggle(view="error_output")
        await pilot.pause()

        assert _pane_lines(app=app) == ["Error output · aaaaaaaa"]


@pytest.mark.parametrize("view", ["error_output", "details"])
@pytest.mark.asyncio
async def test_transcript_held_back_opens_at_the_end(
    history_files: WorkflowHistoryFiles, view: AgentPaneView
) -> None:
    """U2: progress that arrives while another view is shown is painted at its end afterwards."""
    app: WorkflowVisualizerApp = _pane_without_a_workflow(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        pane: AgentPane = app.query_one(AgentPane)
        pane.show_agent(key=_AGENT_A)
        pane.show(view=view)
        await pane.apply_progress(snapshot=_progress(key=_AGENT_A, name="first"))
        await pilot.pause()
        assert not app.query("#agent-preview")

        pane.toggle(view=view)
        await _wait_for_pane(pilot=pilot, app=app, text="first line 30")
        assert not _is_shown_in_pane(app=app, text="first line 1\n")

        # The same for an agent highlighted while the other view is shown.
        pane.toggle(view=view)
        pane.show_agent(key=_AGENT_B)
        await pane.apply_progress(snapshot=_progress(key=_AGENT_B, name="second"))
        await pilot.pause()
        pane.toggle(view=view)
        await _wait_for_pane(pilot=pilot, app=app, text="second line 30")
        assert not _is_shown_in_pane(app=app, text="first line")


@pytest.mark.asyncio
async def test_overlapping_deliveries_mount_one_transcript(history_files: WorkflowHistoryFiles) -> None:
    """U2: two deliveries at once, with the return of the preview between them, share one transcript."""
    app: WorkflowVisualizerApp = _pane_without_a_workflow(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        pane: AgentPane = app.query_one(AgentPane)
        pane.show_agent(key=_AGENT_A)
        await pane.apply_progress(snapshot=_progress(key=_AGENT_A, name="previous"))
        pane.show(view="details")
        pane.show_agent(key=_AGENT_B)
        await pane.apply_progress(snapshot=_progress(key=_AGENT_B, name="first"))
        pane.show(view="preview")

        # Each delivery has to replace the previous agent's transcript with a new one.
        await asyncio.gather(
            pane.apply_progress(snapshot=_progress(key=_AGENT_B, name="second", revision="r2")),
            pane.apply_progress(snapshot=_progress(key=_AGENT_B, name="third", revision="r3")),
        )

        await _wait_for_pane(pilot=pilot, app=app, text="third line 30")
        assert len(app.query(ProgressTranscript)) == 1


@pytest.mark.asyncio
async def test_terminal_codes_in_error_output_never_reach_the_terminal(
    history_files: WorkflowHistoryFiles,
) -> None:
    """Colour codes become colours; a code that resets or moves the terminal does nothing."""
    app: WorkflowVisualizerApp = _pane_without_a_workflow(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        pane: AgentPane = app.query_one(AgentPane)
        pane.show_agent(key=_AGENT_A)
        pane.show(view="error_output")
        pane.apply_error_output(
            error_output=AgentErrorOutputDAO(
                key=_AGENT_A, lines=("\x1b[31mred\x1b[0m [bold]", "\x1b[2Jclear", "reset\x1bc", "move\x9b9A")
            )
        )
        await _wait_for_pane(pilot=pilot, app=app, text="red [bold]")

        painted: str = "\n".join(_pane_lines(app=app))
        assert "clear" in painted.splitlines()
        assert not [character for character in painted if character in "\x1b\x9b"]


@pytest.mark.asyncio
async def test_changed_details_keep_the_readers_place(history_files: WorkflowHistoryFiles) -> None:
    """New facts of the same agent keep the scroll position; another agent starts at the top."""
    app: WorkflowVisualizerApp = _pane_without_a_workflow(files=history_files)

    def _details(*, key: WorkflowSessionKeyDAO, activity: str) -> AgentDetailsDAO:
        """Build details with a prompt that is longer than the pane is high."""
        return AgentDetailsDAO(
            key=key,
            is_launch_recorded=True,
            facts=(AgentFactDAO(label="Activity", value=activity),),
            prompt="\n".join(_numbered_lines(name="prompt", count=40)),
        )

    async with app.run_test(size=_SIZE) as pilot:
        pane: AgentPane = app.query_one(AgentPane)
        pane.show_agent(key=_AGENT_A)
        pane.show(view="details")
        pane.apply_details(details=_details(key=_AGENT_A, activity="output 3s ago"))
        await _wait_for_pane(pilot=pilot, app=app, text="output 3s ago")
        view = app.query_one("#agent-details")
        view.focus()
        await pilot.press("down", "down")
        await pump_until(pilot=pilot, predicate=lambda: view.scroll_y == 2)
        assert _pane_lines(app=app)[1].startswith("prompt line 1 ")

        pane.apply_details(details=_details(key=_AGENT_A, activity="output 4s ago"))
        await pilot.pause()
        assert view.scroll_y == 2
        assert _pane_lines(app=app)[1].startswith("prompt line 1 ")

        pane.show_agent(key=_AGENT_B)
        pane.apply_details(details=_details(key=_AGENT_B, activity="output 5s ago"))
        await _wait_for_pane(pilot=pilot, app=app, text="output 5s ago")
        assert view.scroll_y == 0
