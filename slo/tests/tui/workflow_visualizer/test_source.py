"""The visualizer's source keeps every agent listed, in place and honestly labelled (124.a.1 §8.2 U2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.orchestrator.dao import SubAgentStatusDAO
from src.tui.workflow_visualizer.source import WorkflowVisualizerSource
from src.tui.workflow_visualizer_loader import (
    HeadlessWorkflowVisualizerConfigDAO,
    WorkflowVisualizerLoader,
)
from src.tui.workflows.dao import (
    SessionProgressSnapshotDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
    WorkflowSessionSnapshotDAO,
)
from tests.tui.workflow_history_files import (
    PARENT_SESSION_ID,
    WorkflowHistoryFiles,
    build_fleet_entry,
    build_history_event,
)


@pytest.fixture
def history_files(tmp_path: Path) -> WorkflowHistoryFiles:
    """Create the history root of one resolvable, still empty workflow."""
    files: WorkflowHistoryFiles = WorkflowHistoryFiles(root=tmp_path / "history")
    files.session_metadata()
    return files


@pytest.fixture
def source(history_files: WorkflowHistoryFiles) -> WorkflowVisualizerSource:
    """Read that workflow with the real loader over the real store."""
    return WorkflowVisualizerSource(
        loader=WorkflowVisualizerLoader(
            config=HeadlessWorkflowVisualizerConfigDAO(session_reference=PARENT_SESSION_ID),
            store=FilesystemSessionHistoryStore(root=history_files.root),
        )
    )


def _key(*, session_id: str) -> WorkflowSessionKeyDAO:
    """Build the key of one agent of the workflow under test."""
    return WorkflowSessionKeyDAO(orchestrator_session_id=PARENT_SESSION_ID, session_id=session_id)


def _availability_by_session(*, snapshot: WorkflowSessionSnapshotDAO) -> list[tuple[str, str]]:
    """Return each listed session with its row's availability, in display order."""
    return [(row.key.session_id, row.availability) for row in snapshot.rows]


def _write_ended_run(*, files: WorkflowHistoryFiles, session_id: str) -> None:
    """Write a history whose only run answered and completed."""
    files.history(
        session_id=session_id,
        events=[
            build_history_event(session_id=session_id, sequence=1, kind="run_started"),
            build_history_event(
                session_id=session_id,
                sequence=2,
                kind="assistant_message",
                role="assistant",
                content="All done",
            ),
            build_history_event(session_id=session_id, sequence=3, kind="run_completed"),
        ],
    )


@pytest.mark.asyncio
async def test_second_batch_goes_last(
    history_files: WorkflowHistoryFiles, source: WorkflowVisualizerSource
) -> None:
    """An agent known only from its directory keeps its place when the fleet names a newer one."""
    history_files.child_dir(child="first-batch")
    first: WorkflowSessionSnapshotDAO = await source.load_session_snapshot()

    history_files.fleet(entries=[build_fleet_entry(child="second-batch")])
    second: WorkflowSessionSnapshotDAO = await source.load_session_snapshot()

    assert _availability_by_session(snapshot=first) == [
        (PARENT_SESSION_ID, "available"),
        ("first-batch", "available"),
    ]
    assert _availability_by_session(snapshot=second) == [
        (PARENT_SESSION_ID, "available"),
        ("first-batch", "available"),
        ("second-batch", "available"),
    ]


@pytest.mark.asyncio
async def test_missing_child_stays_listed_as_stale(
    history_files: WorkflowHistoryFiles, source: WorkflowVisualizerSource
) -> None:
    """A read that no longer names an agent keeps its row in place, marked stale, until it returns."""
    both: list[SubAgentStatusDAO] = [build_fleet_entry(child="gone"), build_fleet_entry(child="kept")]
    history_files.fleet(entries=both)
    await source.load_session_snapshot()

    history_files.fleet(entries=both[1:])
    without: WorkflowSessionSnapshotDAO = await source.load_session_snapshot()
    history_files.fleet(entries=both)
    returned: WorkflowSessionSnapshotDAO = await source.load_session_snapshot()

    assert _availability_by_session(snapshot=without) == [
        (PARENT_SESSION_ID, "available"),
        ("gone", "stale"),
        ("kept", "available"),
    ]
    assert without.notice is None
    assert _availability_by_session(snapshot=returned)[1] == ("gone", "available")


@pytest.mark.asyncio
async def test_only_a_sub_agents_transcript_can_be_final(
    history_files: WorkflowHistoryFiles, source: WorkflowVisualizerSource
) -> None:
    """An ended orchestrator may take another turn, so only the ended sub-agent's read is final."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1", status="completed")])
    history_files.orchestrator_status(state="completed", exit_code=0)
    _write_ended_run(files=history_files, session_id=PARENT_SESSION_ID)
    _write_ended_run(files=history_files, session_id="child-1")
    await source.load_session_snapshot()

    orchestrator: SessionProgressSnapshotDAO = await source.load_session_progress(
        key=_key(session_id=PARENT_SESSION_ID)
    )
    sub_agent: SessionProgressSnapshotDAO = await source.load_session_progress(key=_key(session_id="child-1"))

    assert [entry.answer for entry in orchestrator.entries] == ["All done"]
    assert orchestrator.final_read_complete is False
    assert sub_agent.final_read_complete is True


@pytest.mark.asyncio
async def test_unlisted_agent_is_refused(source: WorkflowVisualizerSource) -> None:
    """Asking for an agent the last read did not list is a programming error."""
    await source.load_session_snapshot()

    with pytest.raises(ValueError, match="nobody"):
        await source.load_session_progress(key=_key(session_id="nobody"))


@pytest.mark.asyncio
async def test_orchestrator_is_listed_alone_when_the_first_group_read_is_unavailable(
    history_files: WorkflowHistoryFiles, source: WorkflowVisualizerSource
) -> None:
    """Without good rows the readable orchestrator is listed, and its progress can be read."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1")])
    fleet_path: Path = history_files.root / PARENT_SESSION_ID / "fleet.json"
    readable: bytes = fleet_path.read_bytes()
    _write_ended_run(files=history_files, session_id=PARENT_SESSION_ID)
    fleet_path.write_bytes(b"{damaged")

    unreadable: WorkflowSessionSnapshotDAO = await source.load_session_snapshot()
    progress: SessionProgressSnapshotDAO = await source.load_session_progress(
        key=_key(session_id=PARENT_SESSION_ID)
    )
    fleet_path.write_bytes(readable)
    repaired: WorkflowSessionSnapshotDAO = await source.load_session_snapshot()

    assert [row.key.session_id for row in unreadable.rows] == [PARENT_SESSION_ID]
    assert unreadable.notice == "Workflow group unavailable; retrying on the next refresh."
    assert [entry.answer for entry in progress.entries] == ["All done"]
    assert [row.key.session_id for row in repaired.rows] == [PARENT_SESSION_ID, "child-1"]
    assert repaired.notice is None


@pytest.mark.asyncio
async def test_workflow_is_finished_only_when_a_detached_orchestrator_and_all_agents_ended(
    history_files: WorkflowHistoryFiles, source: WorkflowVisualizerSource
) -> None:
    """A chat whose turn ended is not finished; a detached run is, once its last agent ended."""
    history_files.fleet(entries=[build_fleet_entry(child="child-1", status="running")])
    _write_ended_run(files=history_files, session_id=PARENT_SESSION_ID)
    finished: list[bool] = [source.is_workflow_finished]

    history_files.fleet(entries=[build_fleet_entry(child="child-1", status="aborted")])
    await source.load_session_snapshot()
    finished.append(source.is_workflow_finished)

    history_files.orchestrator_status(state="failed", exit_code=1)
    await source.load_session_snapshot()
    finished.append(source.is_workflow_finished)

    history_files.fleet(entries=[build_fleet_entry(child="child-1", status="running")])
    await source.load_session_snapshot()
    finished.append(source.is_workflow_finished)

    assert finished == [False, False, True, False]


@pytest.mark.asyncio
async def test_only_failed_agents_with_error_output_are_tagged(
    history_files: WorkflowHistoryFiles, source: WorkflowVisualizerSource
) -> None:
    """The tag promises error output of a failure, so it needs both; the orchestrator follows the rule."""
    history_files.fleet(
        entries=[
            build_fleet_entry(child="failed-with", status="failed"),
            build_fleet_entry(child="failed-empty", status="failed"),
            build_fleet_entry(child="failed-without", status="failed"),
            build_fleet_entry(child="completed-with", status="completed"),
        ]
    )
    history_files.error_output(session_id="failed-with", text="Traceback\n")
    history_files.error_output(session_id="failed-empty", text="")
    history_files.error_output(session_id="completed-with", text="progress\n")
    history_files.orchestrator_status(state="failed", exit_code=1)
    history_files.error_output(session_id=PARENT_SESSION_ID, text="boom\n")

    rows: tuple[WorkflowSessionRowDAO, ...] = (await source.load_session_snapshot()).rows

    assert {row.key.session_id: row.has_error_output for row in rows} == {
        PARENT_SESSION_ID: True,
        "failed-with": True,
        "failed-empty": False,
        "failed-without": False,
        "completed-with": False,
    }
