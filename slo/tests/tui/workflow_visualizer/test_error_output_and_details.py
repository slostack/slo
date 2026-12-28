"""Error output and details in the lower pane, over real history files (spec 124.a.2 §9)."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
from textual.geometry import Size
from textual.pilot import Pilot
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import RichLog

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.history.transcript import TranscriptEntryDAO
from src.agents.slo_agent.orchestrator.task_preview import TASK_SUMMARY_PREFIX
from src.tui.workflow_visualizer.app import WorkflowVisualizerApp
from src.tui.workflow_visualizer.dao import (
    AgentDetailsDAO,
    AgentErrorOutputDAO,
    AgentFactDAO,
    AgentPaneView,
)
from src.tui.workflow_visualizer.widgets.agent_pane import AgentPane
from src.tui.workflow_visualizer_loader import (
    HeadlessWorkflowVisualizerConfigDAO,
    WorkflowVisualizerLoader,
)
from src.tui.workflows.dao import SessionProgressSnapshotDAO, WorkflowSessionKeyDAO
from src.tui.workflows.progress_transcript import ProgressTranscript
from tests.tui._scroll_settle import pump_until
from tests.tui.workflow_history_files import PARENT_SESSION_ID, WorkflowHistoryFiles, build_fleet_entry
from tests.tui.workflow_visualizer.test_main_view import (
    _is_shown_in_pane,
    _paragraphs,
    _painted_text,
    _rows,
    _session_list,
    _spoken,
    _transcript,
    _visualizer,
    _wait_for_pane,
    _wait_for_sessions,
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
# Error output (A1 to A4)
# ---------------------------------------------------------------------------


def _write_error_output(*, files: WorkflowHistoryFiles, session_id: str, lines: tuple[str, ...]) -> None:
    """Write one agent's complete captured stderr."""
    files.error_output(session_id=session_id, text="".join(f"{line}\n" for line in lines))


def _error_output(*, app: WorkflowVisualizerApp) -> RichLog:
    """Return the log that shows error output."""
    return app.query_one("#agent-error-output", RichLog)


async def _open_with_highlight(
    *, pilot: Pilot[None], app: WorkflowVisualizerApp, agents: int, highlight: int
) -> None:
    """Wait for every agent, then move the highlight down to the row with this index."""
    await _wait_for_sessions(pilot=pilot, app=app, count=agents)
    await pump_until(pilot=pilot, predicate=lambda: app.focused is _session_list(app=app))
    await pilot.press(*(["down"] * highlight))
    await pump_until(pilot=pilot, predicate=lambda: _session_list(app=app).index == highlight)
    assert _session_list(app=app).index == highlight


@pytest.mark.asyncio
async def test_d_shows_and_hides_error_output(history_files: WorkflowHistoryFiles) -> None:
    """A1: error output is hidden until d, opens at its end, and d returns to the preview's old place."""
    history_files.fleet(entries=[build_fleet_entry(child="failed-1", status="failed")])
    history_files.append_capture(child="failed-1", events=_spoken(text=_paragraphs(name="spoken", count=40)))
    _write_error_output(
        files=history_files, session_id="failed-1", lines=_numbered_lines(name="stderr", count=40)
    )
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=2, highlight=1)
        await _wait_for_pane(pilot=pilot, app=app, text="spoken line 40")
        assert not _is_shown_in_pane(app=app, text="stderr")
        await pilot.press("tab", "pageup")
        await pump_until(pilot=pilot, predicate=lambda: not _is_shown_in_pane(app=app, text="spoken line 40"))
        preview_before: list[str] = _pane_lines(app=app)

        await pilot.press("d")
        await _wait_for_pane(pilot=pilot, app=app, text="stderr line 40")
        assert _pane_lines(app=app)[0] == "Error output · failed-1"
        assert not _is_shown_in_pane(app=app, text="spoken")

        await pilot.press("d")
        await _wait_for_pane(pilot=pilot, app=app, text="spoken")
        await pilot.pause()
        assert _pane_lines(app=app) == preview_before


@pytest.mark.asyncio
async def test_only_a_failed_agent_with_content_is_tagged(history_files: WorkflowHistoryFiles) -> None:
    """A2: the tag needs a failure and content, but d shows the lines of any agent."""
    history_files.fleet(
        entries=[
            build_fleet_entry(child="content1", status="failed", preview=f"{TASK_SUMMARY_PREFIX}Run e2e"),
            build_fleet_entry(child="empty-01", status="failed", preview=f"{TASK_SUMMARY_PREFIX}Run unit"),
            build_fleet_entry(child="no-file1", status="failed", preview=f"{TASK_SUMMARY_PREFIX}Run lint"),
            build_fleet_entry(
                child="complete", status="completed", preview=f"{TASK_SUMMARY_PREFIX}Audit CSS"
            ),
        ]
    )
    _write_error_output(files=history_files, session_id="content1", lines=("boom",))
    _write_error_output(files=history_files, session_id="empty-01", lines=())
    _write_error_output(files=history_files, session_id="complete", lines=("only a warning",))
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=5, highlight=4)
        painted_list: str = _painted_text(app=app, selector="SubAgentFleetPanel")
        assert "content1: [error output] Run e2e" in painted_list
        assert painted_list.count("[error output]") == 1

        await pilot.press("d")

        await _wait_for_pane(pilot=pilot, app=app, text="only a warning")


class _HeldErrorOutputLoader(WorkflowVisualizerLoader):
    """The real loader, whose error output reads wait until the test lets them continue."""

    def __init__(self, *, config: HeadlessWorkflowVisualizerConfigDAO, files: WorkflowHistoryFiles) -> None:
        """Start with reads passing through.

        Args:
            config (HeadlessWorkflowVisualizerConfigDAO): Session reference and refresh options.
            files (WorkflowHistoryFiles): Files of the workflow to read.
        """
        super().__init__(config=config, store=FilesystemSessionHistoryStore(root=files.root))
        self.may_continue: threading.Event = threading.Event()
        self.may_continue.set()
        self.error_output_reads: int = 0

    def load_node_stderr_lines(self, *, parent_session_id: str, session_id: str) -> list[str]:
        """Count the read, wait for permission, then read for real."""
        self.error_output_reads += 1
        assert self.may_continue.wait(timeout=30)
        return super().load_node_stderr_lines(parent_session_id=parent_session_id, session_id=session_id)


def _visualizer_with_held_reads(
    *, files: WorkflowHistoryFiles, follow: bool = False
) -> tuple[WorkflowVisualizerApp, _HeldErrorOutputLoader]:
    """Build the app over a loader whose error output reads the test can hold back."""
    config: HeadlessWorkflowVisualizerConfigDAO = HeadlessWorkflowVisualizerConfigDAO(
        session_reference=PARENT_SESSION_ID, follow=follow, refresh_seconds=0.05
    )
    loader: _HeldErrorOutputLoader = _HeldErrorOutputLoader(config=config, files=files)
    return WorkflowVisualizerApp(config=config, loader=loader), loader


@pytest.mark.asyncio
async def test_moving_the_highlight_keeps_the_view(history_files: WorkflowHistoryFiles) -> None:
    """A3: error output stays open for the next agent, without the first agent's text for a moment."""
    history_files.fleet(
        entries=[build_fleet_entry(child=child, status="failed") for child in ("failed-1", "failed-2")]
    )
    _write_error_output(files=history_files, session_id="failed-1", lines=("boom of the first",))
    app, loader = _visualizer_with_held_reads(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=3, highlight=1)
        await pilot.press("d")
        await _wait_for_pane(pilot=pilot, app=app, text="boom of the first")

        loader.may_continue.clear()
        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="Error output · failed-2")
        assert _pane_lines(app=app) == ["Error output · failed-2"]

        loader.may_continue.set()
        await _wait_for_pane(pilot=pilot, app=app, text="No error output from failed-2.")
        assert _pane_lines(app=app) == ["Error output · failed-2", "No error output from failed-2."]


@pytest.mark.asyncio
async def test_refresh_keeps_the_place_in_error_output(history_files: WorkflowHistoryFiles) -> None:
    """A4: a refresh writes only added lines, keeps a scrolled reader's place and follows the end."""
    lines: tuple[str, ...] = _numbered_lines(name="stderr", count=40)
    history_files.fleet(entries=[build_fleet_entry(child="failed-1", status="failed")])
    _write_error_output(files=history_files, session_id="failed-1", lines=lines)
    app, loader = _visualizer_with_held_reads(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=2, highlight=1)
        await pilot.press("d")
        await _wait_for_pane(pilot=pilot, app=app, text="stderr line 40")
        log: RichLog = _error_output(app=app)
        await pilot.press("tab", "pageup")
        await pump_until(pilot=pilot, predicate=lambda: not _is_shown_in_pane(app=app, text="stderr line 40"))
        await pilot.pause()
        place: float = log.scroll_y
        assert 0 < place < log.max_scroll_y
        strips: list[Strip] = list(log.lines)
        reads_before: int = loader.error_output_reads

        await pilot.press("r")
        await pump_until(pilot=pilot, predicate=lambda: loader.error_output_reads == reads_before + 1)
        await pilot.pause(delay=0.2)
        assert loader.error_output_reads == reads_before + 1
        assert len(log.lines) == len(strips)
        assert all(after is before for after, before in zip(log.lines, strips))
        assert log.scroll_y == place

        _write_error_output(files=history_files, session_id="failed-1", lines=(*lines, "added line"))
        await pilot.press("r")
        await pump_until(pilot=pilot, predicate=lambda: len(log.lines) == 41)
        await pilot.pause()
        assert all(after is before for after, before in zip(log.lines, strips))
        assert log.scroll_y == place

        await pilot.press("end")
        await _wait_for_pane(pilot=pilot, app=app, text="added line")
        _write_error_output(files=history_files, session_id="failed-1", lines=(*lines, "added line", "last"))
        await pilot.press("r")
        await _wait_for_pane(pilot=pilot, app=app, text="last")


@pytest.mark.asyncio
async def test_error_output_still_follows_the_end_after_the_list_grew(
    history_files: WorkflowHistoryFiles,
) -> None:
    """A4: a list that grows takes lines from the pane, but a reader at the end stays there."""
    lines: tuple[str, ...] = _numbered_lines(name="stderr", count=40)
    children: list[str] = ["failed-1"]
    history_files.fleet(entries=[build_fleet_entry(child=child, status="failed") for child in children])
    _write_error_output(files=history_files, session_id="failed-1", lines=lines)
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=2, highlight=1)
        await pilot.press("d")
        await _wait_for_pane(pilot=pilot, app=app, text="stderr line 40")

        children += ["failed-2", "failed-3"]
        history_files.fleet(entries=[build_fleet_entry(child=child, status="failed") for child in children])
        await pilot.press("r")
        await _wait_for_sessions(pilot=pilot, app=app, count=4)

        await _wait_for_pane(pilot=pilot, app=app, text="stderr line 40")


@pytest.mark.asyncio
async def test_slow_read_is_not_restarted_by_refreshes(history_files: WorkflowHistoryFiles) -> None:
    """A read that outlasts many refresh intervals is left to finish, and nothing reads a hidden view."""
    history_files.fleet(entries=[build_fleet_entry(child="failed-1", status="failed")])
    _write_error_output(files=history_files, session_id="failed-1", lines=("boom",))
    app, loader = _visualizer_with_held_reads(files=history_files, follow=True)

    async with app.run_test(size=_SIZE) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=2, highlight=1)
        await pilot.pause(delay=0.3)
        assert loader.error_output_reads == 0

        loader.may_continue.clear()
        await pilot.press("d")
        await pilot.pause(delay=0.5)
        reads_while_held: int = loader.error_output_reads
        loader.may_continue.set()

        assert reads_while_held == 1
        await _wait_for_pane(pilot=pilot, app=app, text="boom")


# ---------------------------------------------------------------------------
# Details (A5, A6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_i_shows_launch_and_end_details(history_files: WorkflowHistoryFiles) -> None:
    """A5: i shows how the orchestrator and a sub-agent were started and why they ended, literally."""
    history_files.orchestrator_context(
        user_prompt="Ship [bold]it[/bold]", system_prompt="You orchestrate.", model=None
    )
    history_files.orchestrator_status(state="failed", exit_code=1)
    history_files.fleet(
        entries=[
            build_fleet_entry(child="failed-1", status="failed").model_copy(
                update={"exit_code": 3, "terminal_reason": "failed", "terminated_by": "watchdog"}
            )
        ]
    )
    history_files.context(
        child="failed-1",
        prompt="Run [bold]e2e[/bold]",
        task_id="run-e2e",
        system_prompt="",
        inactivity_timeout_seconds=7200.0,
        model="gpt-5.4",
        cwd="/work/app",
    )
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=(100, 30)) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=2, highlight=0)
        await pilot.press("i")
        await _wait_for_pane(pilot=pilot, app=app, text="─ System prompt ─")
        orchestrator_lines: list[str] = _pane_lines(app=app)
        assert orchestrator_lines[:2] == ["Details · parent-1", "Model                (unset)"]
        assert orchestrator_lines[2].startswith("Recorded             20")
        assert orchestrator_lines[3:] == [
            "Exit code            1",
            "Reason               failed",
            "─ Prompt ─",
            "Ship [bold]it[/bold]",
            "─ System prompt ─",
            "You orchestrate.",
        ]

        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="Task ID")
        assert _pane_lines(app=app) == [
            "Details · failed-1",
            "Task ID              run-e2e",
            "Model                gpt-5.4",
            "Reasoning level      default",
            "Inactivity timeout   7200.0s",
            "Working directory    /work/app",
            "Exit code            3",
            "Reason               failed",
            "Ended by             watchdog",
            "─ Prompt ─",
            "Run [bold]e2e[/bold]",
            "─ System prompt ─",
            "(empty)",
        ]

        await pilot.press("i")
        await pump_until(pilot=pilot, predicate=lambda: not _is_shown_in_pane(app=app, text="Details"))
        assert app.query_one(AgentPane).view == "preview"


@pytest.mark.asyncio
async def test_details_without_a_recorded_launch(history_files: WorkflowHistoryFiles) -> None:
    """A6: without a launch file the details say so and still show how the agent ended."""
    history_files.fleet(
        entries=[build_fleet_entry(child="failed-1", status="failed").model_copy(update={"exit_code": 3})]
    )
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    async with app.run_test(size=_SIZE) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=2, highlight=1)
        await pilot.press("i")
        await _wait_for_pane(pilot=pilot, app=app, text="No launch details")

        assert _pane_lines(app=app) == [
            "Details · failed-1",
            "No launch details recorded for failed-1.",
            "Exit code            3",
            "Reason               unknown",
            "Ended by             unknown",
        ]


# ---------------------------------------------------------------------------
# Keys (A7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_removed_keys_do_nothing(history_files: WorkflowHistoryFiles) -> None:
    """A7: the old viewer's other keys change nothing, and the footer names the new ones."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1"), build_fleet_entry(child="child-2")])
    app: WorkflowVisualizerApp = _visualizer(files=history_files)

    def _layout() -> dict[Widget, Size]:
        """Return the size of every widget on screen."""
        return {widget: widget.outer_size for widget in app.screen.walk_children(Widget)}

    async with app.run_test(size=_SIZE) as pilot:
        await _open_with_highlight(pilot=pilot, app=app, agents=3, highlight=1)
        await pilot.press("i")
        await _wait_for_pane(pilot=pilot, app=app, text="No launch details")
        await pilot.pause()
        layout_before: dict[Widget, Size] = _layout()
        lines_before: list[str] = _pane_lines(app=app)

        await pilot.press("o", "v", "t", "ctrl+left", "ctrl+right", "ctrl+up", "ctrl+down")
        await pilot.pause()

        assert app.query_one(AgentPane).view == "details"
        assert _session_list(app=app).index == 1
        assert _layout() == layout_before
        assert _pane_lines(app=app) == lines_before
        # The dialog's Enter pair comes first, so only the end is fixed here.
        assert _painted_text(app=app, selector="#visualizer-footer").endswith(
            "i details · d error output · f follow · q quit"
        )


@pytest.mark.asyncio
async def test_view_keys_do_nothing_without_an_agent(history_files: WorkflowHistoryFiles) -> None:
    """An unknown session highlights nobody, so there is no view to show."""
    app: WorkflowVisualizerApp = _visualizer(files=history_files, session_reference="nope")

    async with app.run_test(size=_SIZE) as pilot:
        await pump_until(pilot=pilot, predicate=lambda: app.query_one("#workflow-notice").display)
        await pilot.press("d", "i")
        await pilot.pause()

        assert app.query_one(AgentPane).view == "preview"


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


async def _pane_after_the_only_read(*, pilot: Pilot[None], app: WorkflowVisualizerApp) -> AgentPane:
    """Wait for the read that finds no session, after which the app reads nothing for the pane."""
    await pump_until(pilot=pilot, predicate=lambda: app.query_one("#workflow-notice").display)
    assert app.query_one("#workflow-notice").display
    return app.query_one(AgentPane)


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
        pane: AgentPane = await _pane_after_the_only_read(pilot=pilot, app=app)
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
        pane: AgentPane = await _pane_after_the_only_read(pilot=pilot, app=app)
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
        pane: AgentPane = await _pane_after_the_only_read(pilot=pilot, app=app)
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
        pane: AgentPane = await _pane_after_the_only_read(pilot=pilot, app=app)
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
        pane: AgentPane = await _pane_after_the_only_read(pilot=pilot, app=app)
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
        pane: AgentPane = await _pane_after_the_only_read(pilot=pilot, app=app)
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
