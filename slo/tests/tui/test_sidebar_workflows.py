"""Spec 120.a.5 (part one): workflows launched from a sidebar are listed, opened and aborted.

Real handle files, real history and the real workflow services under ``tmp_path``; the sidebar's
workflows are read by their own owner-scoped service and shown below the sidebar's row. Only the
model provider is doubled, and no provider is ever called.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Optional
from uuid import uuid4

from langchain_core.messages import AIMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.slo_agent.history.dao import SidebarSessionDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.history.store_protocol import SessionHistoryStoreProtocol
from src.agents.slo_agent.orchestrator.dao import AttachedDispatchSnapshotDAO
from src.agents.slo_agent.orchestrator.workflow_registry import WorkflowHandleDAO, WorkflowHandleStore
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import ChannelMessageDAO
from src.tui.sidebar.discussion import SidebarDeliveryChannel, SidebarDiscussion
from src.tui.sidebar.workflow_observation import SidebarWorkflowObservation
from src.tui.workflows.dao import (
    SessionProgressSnapshotDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
)
from src.tui.workflow_visualizer_loader import (
    HeadlessWorkflowVisualizerConfigDAO,
    WorkflowDataDAO,
    WorkflowVisualizerLoader,
)
from src.tui.workflows.service import DetachedWorkflowAppService, WorkflowObservationLoaderFactory
from tests.tui.workflows.test_child_abort_confirmation import _Detached

_MODEL: str = "gpt-5.4"
_WORKFLOW_ORCHESTRATOR: str = "orch-sidebar-wf"


class _QuietPort:
    """View port of a discussion that never opens a view: nothing here starts a sidebar."""

    def is_sidebar_binding_current(self) -> bool:
        """Report the binding as current."""
        return True

    def open_sidebar_view(self, *, key: WorkflowSessionKeyDAO) -> bool:
        """Refuse to open a view."""
        return False

    def request_sidebar_refresh(self) -> None:
        """Ignore refresh requests."""

    async def begin_sidebar_turn(self, *, key: WorkflowSessionKeyDAO, text: str) -> None:
        """Ignore the turn start."""

    async def present_sidebar_event(self, *, key: WorkflowSessionKeyDAO, event: AgentStreamEventDAO) -> None:
        """Ignore the event."""

    async def end_sidebar_turn(
        self, *, key: WorkflowSessionKeyDAO, outcome: object, failure_already_shown: bool
    ) -> None:
        """Ignore the turn end."""

    def close_sidebar_view(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Ignore the close."""

    def show_sidebar_notice(self, *, message: str) -> None:
        """Ignore the notice."""

    def sidebar_delivery_channel(self) -> Optional[SidebarDeliveryChannel]:
        """Offer no channel."""
        return None


class _World:
    """A parent session, its stored sidebars and the workflow services that observe them."""

    def __init__(
        self,
        *,
        tmp_path: Path,
        pid_alive: Callable[[int], bool] = lambda pid: True,
        loader_factory: Optional[WorkflowObservationLoaderFactory] = None,
    ) -> None:
        """Bind real stores under ``tmp_path`` and build the parent's session and services."""
        self.loader_factory: Optional[WorkflowObservationLoaderFactory] = loader_factory
        self.root: Path = tmp_path / "history"
        self.store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=self.root)
        self.handles: WorkflowHandleStore = WorkflowHandleStore(history_root=self.root, pid_alive=pid_alive)
        self.parent_id: str = str(uuid4())
        self.built_for: list[str] = []
        self.session: SloAgentSession = SloAgentSession(
            agent=SloAgent(
                llm=FauxChatModel(responses=[AIMessage(content="unused")]), cwd=str(tmp_path), tools=[]
            ),
            workdir=tmp_path,
            session_id=self.parent_id,
            history_store=self.store,
            enable_history=True,
        )
        self.observation: SidebarWorkflowObservation = SidebarWorkflowObservation(
            service_factory=self._build_sidebar_service, history_root=self.root
        )
        self.discussion: SidebarDiscussion = SidebarDiscussion(
            session=self.session, port=_QuietPort(), workflow_observation=self.observation  # type: ignore[arg-type]
        )
        self.parent_service: DetachedWorkflowAppService = DetachedWorkflowAppService(
            workflow_handle_store=self.handles,
            owner_session_id=self.parent_id,
            attached_snapshot=AttachedDispatchSnapshotDAO.empty,
            history_store=self.store,
        )
        self.parent_service.bind_sidebar_source(source=self.discussion)

    def _build_sidebar_service(
        self, *, sidebar_session_id: str, session: Optional[SloAgentSession] = None
    ) -> DetachedWorkflowAppService:
        """Build the workflow service owned by one sidebar, recording who asked for one."""
        self.built_for.append(sidebar_session_id)
        return DetachedWorkflowAppService(
            workflow_handle_store=self.handles,
            owner_session_id=sidebar_session_id,
            attached_snapshot=AttachedDispatchSnapshotDAO.empty,
            history_store=self.store,
            loader_factory=self.loader_factory,
        )

    async def store_sidebar(self, *, subject: str, with_workflow: bool) -> str:
        """Write one finished sidebar of the parent, optionally owning a running workflow."""
        sidebar_id: str = str(uuid4())
        await self.store.ensure_session(
            session_id=sidebar_id,
            workdir=self.session.workdir,
            model_name=_MODEL,
            parent_session_id=self.parent_id,
            session_role="headless",
            sidebar=SidebarSessionDAO(sidebar_subject=subject, reasoning_level="medium"),
        )
        await self.store.finalize_sidebar_session(
            session_id=sidebar_id, parent_session_id=self.parent_id, status="completed"
        )
        if with_workflow:
            await self.launch_workflow(
                owner_session_id=sidebar_id, orchestrator_session_id=_WORKFLOW_ORCHESTRATOR
            )
        return sidebar_id

    async def launch_workflow(self, *, owner_session_id: str, orchestrator_session_id: str) -> None:
        """Write the handle a launch would leave: owned by ``owner_session_id`` and running."""
        await self.handles.write(
            handle=WorkflowHandleDAO(
                workflow_id=f"wf-{orchestrator_session_id}",
                owner_session_id=owner_session_id,
                orchestrator_session_id=orchestrator_session_id,
                pid=4242,
                brief="review the screener spec",
                cwd=str(self.session.workdir),
                state="running",
            )
        )

    async def listed_rows(self) -> tuple[WorkflowSessionRowDAO, ...]:
        """Read the parent's session list the way the refresh coordinator does."""
        await self.discussion.load_sidebar_sessions()
        return (await self.parent_service.load_session_snapshot()).rows


async def test_workflow_row_survives_restart(tmp_path: Path) -> None:
    """A4: a stored workflow shows under its ended sidebar; sidebars without workflows are not observed."""
    world: _World = _World(tmp_path=tmp_path)
    owning_id: str = await world.store_sidebar(subject="Where do the columns come from?", with_workflow=True)
    empty_id: str = await world.store_sidebar(subject="A plain question", with_workflow=False)

    rows: tuple[WorkflowSessionRowDAO, ...] = await world.listed_rows()

    roles: list[tuple[str, str]] = [(row.role, row.key.session_id) for row in rows]
    owning_index: int = roles.index(("sidebar", owning_id))
    assert roles[owning_index + 1][0] == "orchestrator"
    assert roles[owning_index + 1][1] == _WORKFLOW_ORCHESTRATOR
    assert rows[owning_index + 1].status == "running"
    assert ("sidebar", empty_id) in roles
    assert world.built_for == [owning_id]
    await world.parent_service.close()
    await world.discussion.close()


async def test_sidebar_owns_and_lists_its_workflow(tmp_path: Path) -> None:
    """A1 (listing and opening): the row sits below its sidebar and opens through the sidebar's service."""
    world: _World = _World(tmp_path=tmp_path)
    sidebar_id: str = await world.store_sidebar(subject="Review", with_workflow=True)
    parent_workflow: str = "orch-parent-wf"
    await world.launch_workflow(owner_session_id=world.parent_id, orchestrator_session_id=parent_workflow)

    rows: tuple[WorkflowSessionRowDAO, ...] = await world.listed_rows()

    ids: list[str] = [row.key.session_id for row in rows]
    assert ids.index(parent_workflow) < ids.index(sidebar_id)
    assert ids[ids.index(sidebar_id) + 1] == _WORKFLOW_ORCHESTRATOR
    key: WorkflowSessionKeyDAO = next(row.key for row in rows if row.key.session_id == _WORKFLOW_ORCHESTRATOR)
    progress: SessionProgressSnapshotDAO = await world.parent_service.load_session_progress(key=key)
    assert progress.membership_removed is False
    assert progress.key == key
    parent_key: WorkflowSessionKeyDAO = next(row.key for row in rows if row.key.session_id == parent_workflow)
    assert world.discussion.find_workflow_service(key=parent_key) is None
    await world.parent_service.close()
    await world.discussion.close()


async def test_workflow_outlives_its_sidebar(tmp_path: Path) -> None:
    """A3 (listing and opening): the live sidebar's service keeps serving the row once the sidebar ended."""
    world: _World = _World(tmp_path=tmp_path)
    sidebar_id: str = await world.store_sidebar(subject="Review", with_workflow=True)
    sidebar_session: SloAgentSession = SloAgentSession(
        agent=SloAgent(
            llm=FauxChatModel(responses=[AIMessage(content="unused")]), cwd=str(tmp_path), tools=[]
        ),
        workdir=tmp_path,
        session_id=sidebar_id,
    )
    world.observation.observe_live_sidebar(session=sidebar_session)
    await world.observation.refresh()
    key: WorkflowSessionKeyDAO = world.observation.rows_for(sidebar_session_id=sidebar_id)[0].key
    live_service: Optional[DetachedWorkflowAppService] = world.observation.find_service(key=key)

    await world.observation.observe_ended_sidebars(sidebar_session_ids=(sidebar_id,))
    await world.observation.refresh()

    assert live_service is not None
    assert world.observation.find_service(key=key) is live_service
    assert world.built_for == [sidebar_id]
    progress: SessionProgressSnapshotDAO = await world.parent_service.load_session_progress(key=key)
    assert progress.membership_removed is False
    await world.parent_service.close()
    await world.discussion.close()


async def test_restart_corrects_a_workflow_that_died(tmp_path: Path) -> None:
    """A4: a workflow whose process is gone without a report is not listed as running after a restart."""
    world: _World = _World(tmp_path=tmp_path, pid_alive=lambda pid: False)
    sidebar_id: str = await world.store_sidebar(subject="Review", with_workflow=True)

    rows: tuple[WorkflowSessionRowDAO, ...] = await world.listed_rows()

    ids: list[str] = [row.key.session_id for row in rows]
    assert rows[ids.index(sidebar_id) + 1].status == "stalled"
    await world.parent_service.close()
    await world.discussion.close()


async def test_reconcile_does_not_wait_for_a_slow_group_read(tmp_path: Path) -> None:
    """A report's turn waits only for the handle states, never for the list's transcript reads."""
    reading: asyncio.Event = asyncio.Event()
    release: asyncio.Event = asyncio.Event()

    class _SlowLoader(WorkflowVisualizerLoader):
        """Real loader whose group read waits for the test."""

        async def load_observation_group(self) -> WorkflowDataDAO:
            """Hold the read until released."""
            reading.set()
            await release.wait()
            return await super().load_observation_group()

    def build_slow_loader(
        *, parent_session_id: str, history_store: SessionHistoryStoreProtocol
    ) -> WorkflowVisualizerLoader:
        """Build the slow loader for one workflow."""
        return _SlowLoader(
            config=HeadlessWorkflowVisualizerConfigDAO(session_reference=parent_session_id),
            store=history_store,
        )

    world: _World = _World(tmp_path=tmp_path, loader_factory=build_slow_loader)
    sidebar_id: str = await world.store_sidebar(subject="Review", with_workflow=True)
    listing: asyncio.Task[tuple[WorkflowSessionRowDAO, ...]] = asyncio.create_task(world.listed_rows())
    try:
        await asyncio.wait_for(reading.wait(), timeout=10)

        await asyncio.wait_for(world.observation.reconcile(sidebar_session_id=sidebar_id), timeout=5)

        assert not listing.done()
    finally:
        release.set()
        await listing
        await world.parent_service.close()
        await world.discussion.close()


async def test_one_unreadable_sidebar_keeps_other_rows(tmp_path: Path) -> None:
    """A sidebar whose workflows cannot be read hides neither the other sidebars' rows nor the parent's."""
    world: _World = _World(tmp_path=tmp_path)
    good_id: str = await world.store_sidebar(subject="Good", with_workflow=True)
    bad_id: str = await world.store_sidebar(subject="Bad", with_workflow=False)
    bad_handles: Path = world.root / bad_id / "workflows"
    bad_handles.mkdir(parents=True)
    (bad_handles / "wf-broken.json").write_text("{not json", encoding="utf-8")
    await world.launch_workflow(owner_session_id=world.parent_id, orchestrator_session_id="orch-parent-wf")

    ids: list[str] = [row.key.session_id for row in await world.listed_rows()]

    assert "orch-parent-wf" in ids
    assert ids[ids.index(good_id) + 1] == _WORKFLOW_ORCHESTRATOR
    await world.parent_service.close()
    await world.discussion.close()


async def test_abort_uses_the_owning_service(tmp_path: Path) -> None:
    """A5: aborting a sidebar workflow's child commits the request under the sidebar's owner only."""
    detached: _Detached = _Detached(root=tmp_path / "history")
    await detached.seed()
    sidebar_id: str = detached.service._owner_session_id
    observation: SidebarWorkflowObservation = SidebarWorkflowObservation(
        service_factory=lambda *, sidebar_session_id, session=None: detached.service,
        history_root=detached.root,
    )
    parent_handles: WorkflowHandleStore = WorkflowHandleStore(
        history_root=detached.root, pid_alive=lambda pid: True
    )
    parent_id: str = str(uuid4())
    session: SloAgentSession = SloAgentSession(
        agent=SloAgent(
            llm=FauxChatModel(responses=[AIMessage(content="unused")]), cwd=str(tmp_path), tools=[]
        ),
        workdir=tmp_path,
        session_id=parent_id,
        history_store=FilesystemSessionHistoryStore(root=detached.root),
        enable_history=True,
    )
    discussion: SidebarDiscussion = SidebarDiscussion(
        session=session, port=_QuietPort(), workflow_observation=observation  # type: ignore[arg-type]
    )
    parent_service: DetachedWorkflowAppService = DetachedWorkflowAppService(
        workflow_handle_store=parent_handles,
        owner_session_id=parent_id,
        attached_snapshot=AttachedDispatchSnapshotDAO.empty,
        history_store=FilesystemSessionHistoryStore(root=detached.root),
    )
    parent_service.bind_sidebar_source(source=discussion)
    observation.observe_live_sidebar(
        session=SloAgentSession(
            agent=SloAgent(
                llm=FauxChatModel(responses=[AIMessage(content="unused")]), cwd=str(tmp_path), tools=[]
            ),
            workdir=tmp_path,
            session_id=sidebar_id,
        )
    )
    await parent_service.load_session_snapshot()
    child_key: WorkflowSessionKeyDAO = detached.key
    assert discussion.find_workflow_service(key=child_key) is detached.service

    parent_service.begin_child_abort(target=detached.target())
    progress: SessionProgressSnapshotDAO = await parent_service.load_session_progress(key=child_key)
    outcome = await parent_service.request_child_abort(target=detached.target())

    assert progress.notice is not None and progress.abort_target is None
    assert outcome.outcome == "requested"
    assert len(detached.request_files()) == 1
    assert parent_service._abort_requests == {}
    await parent_service.close()
    await discussion.close()


# ---------------------------------------------------------------------------
# Journeys in the real TUI (a sidebar launches a workflow and sub-agents)
# ---------------------------------------------------------------------------

import fcntl  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
from collections.abc import AsyncIterator  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from typing import Any  # noqa: E402
from unittest.mock import patch  # noqa: E402

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session  # noqa: E402
from src.agents.slo_agent.history.filesystem_store import default_history_root  # noqa: E402
from src.agents.slo_agent.orchestrator.notifier import WorkflowNotifier  # noqa: E402
from src.tui.workflows.dao import WorkflowSessionSnapshotDAO  # noqa: E402
from tests.tui.test_code_command import transcript_lines  # noqa: E402
from tests.tui.test_sidebar_discussion import SUBJECT, SidebarWorld, sidebar_world  # noqa: E402
from tests.tui.test_sidebar_full_session import call, model, open_sidebar, say, sidebar_id_of  # noqa: E402
from tests.tui.test_sidebar_live_transcript import painted  # noqa: E402
from tests.tui.test_sidebar_send_to_parent import queue_rows  # noqa: E402

_REAL_SPAWN = asyncio.create_subprocess_exec


class _SpawnedProcesses:
    """Stands in for process creation: every spawn becomes a real, idle process (keeping its
    ``--session-id``, which is how the reaper recognises a child) that we can inspect and stop."""

    def __init__(self) -> None:
        """Start with no process."""
        self.started: list[asyncio.subprocess.Process] = []

    async def __call__(self, *argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        """Start an idle process in place of the requested one; the request is never executed."""
        passed: dict[str, Any] = {
            key: value
            for key, value in kwargs.items()
            if key in {"stdin", "stdout", "stderr", "limit", "start_new_session"}
        }
        identity: list[str] = (
            ["--session-id", argv[argv.index("--session-id") + 1]] if "--session-id" in argv else []
        )
        process: asyncio.subprocess.Process = await _REAL_SPAWN(
            sys.executable, "-c", "import time; time.sleep(600)", *identity, **passed
        )
        self.started.append(process)
        return process

    def stop_all(self) -> None:
        """Kill every process still running; tests call this in ``finally``."""
        for process in self.started:
            if process.returncode is None:
                process.kill()


@asynccontextmanager
async def _fake_spawning() -> AsyncIterator[_SpawnedProcesses]:
    """Route every process creation of the tools through ``_SpawnedProcesses`` and always stop them."""
    spawned: _SpawnedProcesses = _SpawnedProcesses()
    try:
        with patch("asyncio.create_subprocess_exec", spawned):
            yield spawned
    finally:
        spawned.stop_all()
        await asyncio.gather(*(process.wait() for process in spawned.started), return_exceptions=True)


def _workflow_handles_of(*, owner_session_id: str) -> list[dict[str, Any]]:
    """Read the handle files an owner's launches left under the default history root."""
    folder = default_history_root() / owner_session_id / "workflows"
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.json"))]


async def _snapshot(*, world: SidebarWorld) -> WorkflowSessionSnapshotDAO:
    """Read the parent's session list the way the refresh coordinator does."""
    return await world.app._workflow_app_service.load_session_snapshot()  # type: ignore[union-attr]


def _launch(*, brief: str) -> Any:
    """Return the model turn that calls ``launch_workflow``."""
    return call(name="launch_workflow", args={"brief": brief})


async def _launched(*, world: SidebarWorld, screen: Any) -> dict[str, Any]:
    """Wait for the sidebar's launch to finish and return its handle file."""
    await world.wait(
        description="workflow handle written",
        predicate=lambda: bool(_workflow_handles_of(owner_session_id=sidebar_id_of(world=world))),
    )
    await world.wait(description="launch answered", predicate=lambda: "Launched." in painted(screen=screen))
    return _workflow_handles_of(owner_session_id=sidebar_id_of(world=world))[0]


async def test_sidebar_owns_and_lists_its_workflow_in_the_tui(tmp_path: Path) -> None:
    """A1: a sidebar's launch is owned by the sidebar and its row appears directly below the sidebar row."""
    provider = model(responses=[_launch(brief="Review the screener spec"), say(text="Launched.")])
    async with _fake_spawning() as spawned, sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        handle: dict[str, Any] = await _launched(world=world, screen=screen)

        rows = (await _snapshot(world=world)).rows

        sidebar_id: str = sidebar_id_of(world=world)
        assert handle["owner_session_id"] == sidebar_id
        assert not (default_history_root() / world.session.session_id / "workflows").exists()
        position: int = next(index for index, row in enumerate(rows) if row.key.session_id == sidebar_id)
        assert rows[position + 1].key.session_id == handle["orchestrator_session_id"]
        assert rows[position + 1].role == "orchestrator"
        assert len(spawned.started) == 1
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


async def test_report_reaches_only_the_sidebar(tmp_path: Path) -> None:
    """A2: the workflow's notes and final report run in the sidebar; the parent's queue and history stay put."""
    provider = model(
        responses=[_launch(brief="Review the screener spec"), say(text="Launched."), say(text="Report read.")]
    )
    async with _fake_spawning(), sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        handle: dict[str, Any] = await _launched(world=world, screen=screen)
        parent_queue_before = queue_rows(world=world)
        notifier: WorkflowNotifier = WorkflowNotifier(
            gateway=world.app._channel_gateway,  # type: ignore[arg-type]
            target_session_id=sidebar_id_of(world=world),
            orchestrator_session_id=handle["orchestrator_session_id"],
            workflow_id=handle["workflow_id"],
        )

        await notifier.started(brief_preview="Review the screener spec")
        await world.wait(
            description="note shown in the sidebar",
            predicate=lambda: f"[workflow {handle['workflow_id']}] started" in painted(screen=screen),
        )
        await notifier.completed(synthesis="SYNTHESIS-MARK", result_json="{}")
        await world.wait(
            description="report answered", predicate=lambda: "Report read." in painted(screen=screen)
        )

        assert f"Workflow {handle['workflow_id']} completed" in painted(screen=screen)
        await world.wait(
            description="report turn recorded",
            predicate=lambda: world.completed_runs(session_id=sidebar_id_of(world=world)) == 2,
        )
        assert queue_rows(world=world) == parent_queue_before
        parent_log: Path = tmp_path / "history" / world.session.session_id / "events.jsonl"
        assert not parent_log.exists() or "SYNTHESIS-MARK" not in parent_log.read_text(encoding="utf-8")
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


async def test_workflow_outlives_its_sidebar_in_the_tui(tmp_path: Path) -> None:
    """A3: ending the sidebar leaves the process alive, shows the notice and keeps the row openable."""
    provider = model(responses=[_launch(brief="Review the screener spec"), say(text="Launched.")])
    async with _fake_spawning() as spawned, sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        handle: dict[str, Any] = await _launched(world=world, screen=screen)
        await _snapshot(world=world)

        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        await world.wait(
            description="sidebar ended", predicate=lambda: world.app._sidebar._live is None  # type: ignore[union-attr]
        )

        assert spawned.started[0].returncode is None
        assert os.getsid(spawned.started[0].pid) == spawned.started[0].pid
        await world.wait(
            description="running notice",
            predicate=lambda: "1 workflow is still running. Open it from Ongoing workflow tasks."
            in world.notices(),
        )
        rows = (await _snapshot(world=world)).rows
        row = next(row for row in rows if row.key.session_id == handle["orchestrator_session_id"])
        progress = await world.app._workflow_app_service.load_session_progress(key=row.key)  # type: ignore[union-attr]
        assert progress.membership_removed is False


async def test_late_report_reaches_nobody(tmp_path: Path) -> None:
    """A3: a report sent after the sidebar ended is refused: no turn, no row and no parent line."""
    provider = model(
        responses=[_launch(brief="Review the screener spec"), say(text="Launched."), say(text="Report read.")]
    )
    launch_turn_ended: asyncio.Event = asyncio.Event()
    async with _fake_spawning(), sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        end_sidebar_turn = world.app.end_sidebar_turn

        async def end_turn_and_signal(**turn: Any) -> None:
            """Run the app's own turn-end step, then signal it; the run is already stored by then."""
            await end_sidebar_turn(**turn)
            launch_turn_ended.set()

        with patch.object(world.app, "end_sidebar_turn", end_turn_and_signal):
            screen = await open_sidebar(world=world)
            handle: dict[str, Any] = await _launched(world=world, screen=screen)
            # "Launched." is painted before the run finishes: ending the sidebar now would abort it.
            await launch_turn_ended.wait()
        sidebar_id: str = sidebar_id_of(world=world)
        await world.pilot.click("#end-sidebar")
        await world.wait(
            description="sidebar ended", predicate=lambda: world.app._sidebar._live is None  # type: ignore[union-attr]
        )
        rows_before = queue_rows(world=world)
        gateway = world.app._channel_gateway
        notifier: WorkflowNotifier = WorkflowNotifier(
            gateway=gateway,  # type: ignore[arg-type]
            target_session_id=sidebar_id,
            orchestrator_session_id=handle["orchestrator_session_id"],
            workflow_id=handle["workflow_id"],
        )

        await notifier.completed(synthesis="LATE-MARK", result_json="{}")

        pending = await gateway.list_pending_inbound_messages(  # type: ignore[union-attr]
            recipient_id=channel_participant_id_for_session(session_id=sidebar_id)
        )
        assert pending == []
        assert queue_rows(world=world) == rows_before
        assert world.completed_runs(session_id=sidebar_id) == 1
        assert not any("LATE-MARK" in text for text, _ in transcript_lines(app=world.app))


async def test_finished_workflow_is_not_announced_and_never_delays_the_end(tmp_path: Path) -> None:
    """The end is stored and the slot freed even while the dead workflow's handle is locked elsewhere."""
    provider = model(responses=[_launch(brief="Review the screener spec"), say(text="Launched.")])
    async with _fake_spawning() as spawned, sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        handle: dict[str, Any] = await _launched(world=world, screen=screen)
        sidebar_id: str = sidebar_id_of(world=world)
        spawned.started[0].kill()
        await spawned.started[0].wait()
        folder: Path = default_history_root() / sidebar_id / "workflows"
        with (folder / f"{handle['workflow_id']}.json.lock").open("w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            await world.pilot.click("#end-sidebar")
            await world.wait(
                description="sidebar ended", predicate=lambda: world.app._sidebar._live is None  # type: ignore[union-attr]
            )
            assert world.sidebar_record(sidebar_id=sidebar_id)["sidebar"]["status"] == "completed"  # type: ignore[index]
        await world.wait(
            description="handle corrected",
            predicate=lambda: _workflow_handles_of(owner_session_id=sidebar_id)[0]["state"] == "failed",
        )
        await world.app._sidebar.close()  # type: ignore[union-attr]
        assert not any("still running" in notice for notice in world.notices())


async def test_sub_agents_stop_with_the_sidebar(tmp_path: Path) -> None:
    """A6: a sub-agent still running when the sidebar ends has exited."""
    task: dict[str, str] = {"task_id": "t1", "task_summary": "Check the fixture file", "prompt": "check it"}
    provider = model(responses=[call(name="spawn_sub_agents", args={"mode": "parallel", "tasks": [task]})])
    async with _fake_spawning() as spawned, sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        await open_sidebar(world=world)
        await world.wait(description="sub-agent started", predicate=lambda: len(spawned.started) == 1)

        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        await world.wait(
            description="sidebar ended", predicate=lambda: world.app._sidebar._live is None  # type: ignore[union-attr]
        )

        await world.wait(
            description="sub-agent exited", predicate=lambda: spawned.started[0].returncode is not None
        )
