"""Spec 120.a.5 (part one): workflows launched from a sidebar are listed, opened and aborted.

Real handle files, real history and the real workflow services under ``tmp_path``; the sidebar's
workflows are read by their own owner-scoped service and shown below the sidebar's row. Only the
model provider is doubled, and no provider is ever called.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional
from uuid import uuid4

from langchain_core.messages import AIMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.slo_agent.history.dao import SidebarSessionDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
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
from src.tui.workflows.service import DetachedWorkflowAppService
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

    def __init__(self, *, tmp_path: Path) -> None:
        """Bind real stores under ``tmp_path`` and build the parent's session and services."""
        self.root: Path = tmp_path / "history"
        self.store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=self.root)
        self.handles: WorkflowHandleStore = WorkflowHandleStore(
            history_root=self.root, pid_alive=lambda pid: True
        )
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

    def _build_sidebar_service(self, *, sidebar_session_id: str) -> DetachedWorkflowAppService:
        """Build the workflow service owned by one sidebar, recording who asked for one."""
        self.built_for.append(sidebar_session_id)
        return DetachedWorkflowAppService(
            workflow_handle_store=self.handles,
            owner_session_id=sidebar_session_id,
            attached_snapshot=AttachedDispatchSnapshotDAO.empty,
            history_store=self.store,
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
        service_factory=lambda *, sidebar_session_id: detached.service, history_root=detached.root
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

    outcome = await parent_service.request_child_abort(target=detached.target())

    assert outcome.outcome == "requested"
    assert len(detached.request_files()) == 1
    assert parent_service._abort_requests == {}
    await parent_service.close()
    await discussion.close()
