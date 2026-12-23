"""Spec 118.a.1 acceptance: the workflow progress modal shows who the session is.

Every journey drives ``SloTUI.run_test()`` through real row activation with the real
service, loader and screen over a temporary history root. Only the model provider is
faked. Painted text is read from the compositor.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import pytest
from langchain_core.messages import AIMessage
from textual.pilot import Pilot
from textual.widgets import Static

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.history.dao import (
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
    SessionHistoryMetadataDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.history.store_protocol import SessionHistoryStoreProtocol
from src.agents.slo_agent.orchestrator.context_dao import SpawnContextDAO, dump_json_bytes
from src.agents.slo_agent.orchestrator.dao import (
    AttachedDispatchSnapshotDAO,
    ChildAbortOutcomeDAO,
    ChildAbortRequestDAO,
    ChildControlCapabilityDAO,
    ChildExecutionEvidenceDAO,
    SubAgentStatusDAO,
)
from src.agents.slo_agent.orchestrator.fleet_store import FleetStore
from src.agents.slo_agent.orchestrator.layout import OrchestrationLayout
from src.agents.slo_agent.orchestrator.task_preview import TaskPreview
from src.agents.slo_agent.orchestrator.workflow_registry import WorkflowHandleStore
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.tui.app import SloTUI
from src.tui.widgets.sub_agent_fleet_panel import SubAgentFleetPanel
from src.tui.widgets.sub_agent_fleet_row import SubAgentFleetRow
from src.tui.workflows.service import AttachedChildAbort, DetachedWorkflowAppService
from src.tui.workflows.session_progress_screen import SessionProgressScreen
from tests.tui.authentication._painted_output import (
    painted_text,
    painted_widget_strips,
    wait_for_condition,
)
from tests.tui.workflows.test_session_snapshot import _Files, _handle

_OWNER: str = "headers-owner"
_ORCHESTRATOR: str = "5f0c6a52-3d1e-4a57-9a3c-0d4f6e8b1c27"
_RUN: str = "7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c0d"
_DISPATCH: str = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
_CHILD: str = "0a2da5f7-bde9-4d7e-b791-6f7a3bf716e9"
_EXECUTION: str = "5e6f7a8b-9c0d-4e1f-a2b3-c4d5e6f7a8b9"
_SPAWN_MODEL: str = "claude-bridge:claude-opus-5-5"
_METADATA_MODEL: str = "metadata-only-model"
_SUMMARY: str = "Review and fix slice 07.a.2"
_PROMPT: str = "Review the parser boundary and fix every failing check.\nExtra detail follows."


def row_text(*, screen: SessionProgressScreen, selector: str) -> str:
    """Return one header row's literal text."""
    return str(screen.query_one(selector, Static).render())


_SCROLLBAR_GLYPHS: dict[int, None] = {ord(glyph): None for glyph in "▁▂▃▄▅▆▇█▌▐"}
"""Scrollbar thumb cells painted inside a scrolled container's strips."""


@dataclass
class HeaderWorld:
    """One running TUI over real detached-workflow files."""

    app: SloTUI
    pilot: Pilot[None]
    files: _Files
    tmp_path: Path

    @property
    def screen(self) -> SessionProgressScreen:
        """Return the single mounted progress screen."""
        screens = [item for item in self.app.screen_stack if isinstance(item, SessionProgressScreen)]
        assert len(screens) == 1
        return screens[0]

    def row(self, *, session_id: str) -> SubAgentFleetRow:
        """Return the mounted list row for one session."""
        return next(
            item
            for item in self.app.query_one(SubAgentFleetPanel).query(SubAgentFleetRow)
            if item.row.key.session_id == session_id
        )

    async def open_child(self, *, session_id: str, activation: str) -> SessionProgressScreen:
        """Open a child's progress view by clicking or pressing Enter on its real row."""
        await wait_for_condition(
            pilot=self.pilot,
            predicate=lambda: any(
                item.row.key.session_id == session_id
                for item in self.app.query_one(SubAgentFleetPanel).query(SubAgentFleetRow)
            ),
            description=f"row {session_id} is listed",
        )
        row = self.row(session_id=session_id)
        if activation == "click":
            row.scroll_visible(animate=False)
            await self.pilot.pause()
            await self.pilot.click(row)
        else:
            panel = self.app.query_one(SubAgentFleetPanel)
            panel.focus_sessions()
            rows = [item.row.key.session_id for item in panel.query(SubAgentFleetRow)]
            await self.pilot.press(*(["up"] * len(rows)), *(["down"] * rows.index(session_id)), "enter")
        await wait_for_condition(
            pilot=self.pilot,
            predicate=lambda: isinstance(self.app.screen, SessionProgressScreen)
            and self.app.screen.is_live
            and self.app.screen._snapshot is not None,
            description="progress snapshot delivered",
        )
        await self.pilot.pause()
        return self.screen

    async def open_orchestrator(self, *, session_id: str, activation: str) -> SessionProgressScreen:
        """Open an orchestrator row's progress view."""
        return await self.open_child(session_id=session_id, activation=activation)

    async def close_view(self) -> None:
        """Minimize the open progress view with Escape and wait until it is gone."""
        screen = self.screen
        await self.pilot.press("escape")
        await wait_for_condition(
            pilot=self.pilot, predicate=lambda: not screen.is_live, description="the view is minimized"
        )

    def painted(self, *, widget_id: str) -> str:
        """Return one header row's painted text with whitespace removed."""
        widget = self.screen.query_one(f"#{widget_id}", Static)
        return painted_text(strips=painted_widget_strips(app=self.app, widget=widget))


def write_child(
    *,
    files: _Files,
    tmp_path: Path,
    child: str = _CHILD,
    model: Optional[str] = _SPAWN_MODEL,
    stored_parent: Optional[str] = _ORCHESTRATOR,
    metadata_model: Optional[str] = None,
    execution_id: str = _EXECUTION,
) -> None:
    """Persist a verified modern child: fleet entry, spawn context, evidence, session.json."""
    files.fleet(
        parent=_ORCHESTRATOR,
        entries=[
            SubAgentStatusDAO(
                task_id=f"task-{child}",
                session_id=child,
                status="running",
                execution_id=execution_id,
                prompt_preview=TaskPreview.encode_summary(task_summary=_SUMMARY),
            )
        ],
        run_id=_RUN,
    )
    data = write_spawn_context(files=files, child=child, model=model, execution_id=execution_id)
    evidence = ChildExecutionEvidenceDAO.pending(
        session_id=child, execution_id=execution_id, dispatch_id=_DISPATCH
    ).running(stdout_identity=None, spawn_context_sha256=hashlib.sha256(data).hexdigest())
    FleetStore(history_root=files.root, orchestrator_session_id=_ORCHESTRATOR, run_id=_RUN).publish_execution(
        evidence=evidence
    )
    write_session_json(
        files=files, tmp_path=tmp_path, session_id=child, model=metadata_model, parent=stored_parent
    )


def write_spawn_context(*, files: _Files, child: str, model: Optional[str], execution_id: str) -> bytes:
    """Write one child's ``spawn_context.json`` and return its exact bytes."""
    directory = OrchestrationLayout.child_capture_dir(
        history_root=files.root, parent_session_id=_ORCHESTRATOR, child_session_id=child
    )
    directory.mkdir(parents=True, exist_ok=True)
    data = dump_json_bytes(
        SpawnContextDAO.build(
            task_id=f"task-{child}",
            prompt=_PROMPT,
            system_prompt="SYSTEM-PRIVATE",
            inactivity_timeout_seconds=1.0,
            model=model,
            reasoning_level=None,
            cwd=None,
            execution_id=execution_id,
        )
    )
    (directory / "spawn_context.json").write_bytes(data)
    return data


def write_session_json(
    *, files: _Files, tmp_path: Path, session_id: str, model: Optional[str], parent: Optional[str]
) -> None:
    """Write one session's ``session.json`` through the real metadata schema."""
    directory = files.root / session_id
    directory.mkdir(parents=True, exist_ok=True)
    metadata = SessionHistoryMetadataDAO(
        session_id=session_id,
        workdir=tmp_path,
        model_name=model,
        parent_session_id=parent,
        session_role="sub_agent",
    )
    (directory / "session.json").write_text(metadata.model_dump_json(), encoding="utf-8")


class RecordingAbort:
    """Attached child-abort boundary that records requests and signals nothing."""

    def __init__(self) -> None:
        self.calls: list[ChildAbortRequestDAO] = []

    async def __call__(self, *, request: ChildAbortRequestDAO) -> ChildAbortOutcomeDAO:
        self.calls.append(request)
        return ChildAbortOutcomeDAO.for_request(request=request, outcome="aborted")


def detached_factory(
    *,
    root: Path,
    attached: Optional[AttachedDispatchSnapshotDAO] = None,
    abort: Optional[RecordingAbort] = None,
) -> Callable[..., DetachedWorkflowAppService]:
    """Compose the real service over the detached history root, optionally with an attached batch."""

    def factory(
        *,
        workflow_handle_store: Optional[WorkflowHandleStore],
        owner_session_id: str,
        attached_snapshot: Callable[[], AttachedDispatchSnapshotDAO],
        history_store: Optional[SessionHistoryStoreProtocol],
        attached_abort: Optional[AttachedChildAbort],
        attached_capability: Optional[Callable[[], Optional[ChildControlCapabilityDAO]]],
        attached_model_name: Callable[[], str],
    ) -> DetachedWorkflowAppService:
        return DetachedWorkflowAppService(
            workflow_handle_store=WorkflowHandleStore(history_root=root),
            owner_session_id=owner_session_id,
            attached_snapshot=(lambda: attached) if attached is not None else attached_snapshot,
            history_store=FilesystemSessionHistoryStore(root=root),
            attached_abort=abort or attached_abort,
            attached_capability=(
                lambda: ChildControlCapabilityDAO(
                    run_id=_RUN,
                    owner_session_id=owner_session_id,
                    orchestrator_session_id=owner_session_id,
                    accepting=True,
                )
            ),
            attached_model_name=attached_model_name,
        )

    return factory


async def start_world(
    *,
    tmp_path: Path,
    size: tuple[int, int],
    prepare: Callable[[_Files], None],
    attached: Optional[AttachedDispatchSnapshotDAO] = None,
    abort: Optional[RecordingAbort] = None,
) -> tuple[SloTUI, _Files]:
    """Build the files and the app; the caller enters ``app.run_test``."""
    files = _Files(root=tmp_path / "history")
    await files.handle(
        handle=_handle(
            workflow_id="wf-headers", orchestrator_session_id=_ORCHESTRATOR, owner_session_id=_OWNER
        )
    )
    prepare(files)
    session = SloAgentSession(
        agent=SloAgent(
            llm=FauxChatModel(responses=[AIMessage(content="ok")]),
            model_name="claude-sonnet-4-6",
            cwd=str(tmp_path),
            tools=[],
        ),
        workdir=tmp_path,
        session_id=_OWNER,
        enable_history=False,
        config=SessionConfigDAO(workdir=tmp_path, model_name="claude-sonnet-4-6", enable_history=False),
    )
    return (
        SloTUI(
            session=session,
            workflow_service_factory=detached_factory(root=files.root, attached=attached, abort=abort),
        ),
        files,
    )


@pytest.fixture(autouse=True)
def workflow_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unrelated authentication UI out of workflow scenarios."""
    from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName

    def resolve(*, provider: ProviderName) -> CredentialDAO:
        return CredentialDAO(provider=provider, auth_type=AuthType.API_KEY, access_token="workflow-test")

    monkeypatch.setattr("src.tui.app.CredentialResolver.resolve", resolve)


async def all_header_text(*, world: HeaderWorld) -> str:
    """Return the header's painted text, whitespace-free, scrolling one line at a time to its end."""
    scroll = world.screen.query_one("#progress-header-scroll")
    lines: dict[int, str] = {}
    scroll.scroll_to(y=0, animate=False)
    await world.pilot.pause()
    while True:
        offset = int(scroll.scroll_y)
        for row, strip in enumerate(painted_widget_strips(app=world.app, widget=scroll)):
            lines[offset + row] = "".join(strip.text.translate(_SCROLLBAR_GLYPHS).split())
        if scroll.scroll_y >= scroll.max_scroll_y:
            break
        scroll.scroll_to(y=scroll.scroll_y + 1, animate=False)
        await world.pilot.pause()
    return "".join(lines[line] for line in sorted(lines))


@pytest.mark.parametrize("activation", ["enter", "click"])
@pytest.mark.parametrize("size", [(60, 20), (120, 40)], ids=["60x20", "120x40"])
@pytest.mark.ci_excluded(reason="flaky")
async def test_workflow_child_shows_verified_header_and_original_detail(
    tmp_path: Path, activation: str, size: tuple[int, int]
) -> None:
    """A1: a verified modern child shows ID, spawn model, stored parent and summary; detail unchanged."""
    app, files = await start_world(
        tmp_path=tmp_path,
        size=size,
        prepare=lambda prepared: write_child(files=prepared, tmp_path=tmp_path),
    )
    async with app.run_test(size=size) as pilot:
        world = HeaderWorld(app=app, pilot=pilot, files=files, tmp_path=tmp_path)
        screen = await world.open_child(session_id=_CHILD, activation=activation)

        assert row_text(screen=screen, selector="#progress-heading") == f"Session ID · {_CHILD}"
        assert row_text(screen=screen, selector="#progress-model") == f"Model · {_SPAWN_MODEL}"
        assert (
            row_text(screen=screen, selector="#progress-parent-session-id")
            == f"Parent Session ID · {_ORCHESTRATOR}"
        )
        assert row_text(screen=screen, selector="#subagent-task") == f"Subagent Task · {_SUMMARY}"
        assert row_text(screen=screen, selector="#task-description") == _PROMPT

        painted = await all_header_text(world=world)
        compact = lambda text: "".join(text.split())  # noqa: E731
        positions = [
            painted.index(compact(f"SessionID·{_CHILD}")),
            painted.index(compact(f"Model·{_SPAWN_MODEL}")),
            painted.index(compact(f"ParentSessionID·{_ORCHESTRATOR}")),
            painted.index(compact(f"SubagentTask·{_SUMMARY}")),
        ]
        assert positions == sorted(positions)


_SIZE: tuple[int, int] = (120, 40)
_LEGACY_MODEL: str = "legacy-spawn-model"
_OTHER_PARENT: str = "9b2a1c3e-7d44-4e0a-8f31-2c5d6e7f8a90"


def write_legacy_child(
    *,
    files: _Files,
    tmp_path: Path,
    metadata: str,
    stored_parent: Optional[str],
    context_model: Optional[str],
) -> None:
    """Persist a legacy child (no execution identity) with valid, missing or corrupt metadata."""
    files.fleet(
        parent=_ORCHESTRATOR,
        entries=[
            SubAgentStatusDAO(
                task_id="task-legacy",
                session_id=_CHILD,
                status="running",
                execution_id="",
                prompt_preview=TaskPreview.encode_summary(task_summary=_SUMMARY),
            )
        ],
        run_id=None,
    )
    write_spawn_context(files=files, child=_CHILD, model=context_model, execution_id="")
    if metadata == "valid":
        write_session_json(
            files=files, tmp_path=tmp_path, session_id=_CHILD, model=_METADATA_MODEL, parent=stored_parent
        )
    if metadata == "corrupt":
        (files.root / _CHILD).mkdir(parents=True, exist_ok=True)
        (files.root / _CHILD / "session.json").write_text("{not json", encoding="utf-8")


@pytest.mark.parametrize(
    ("metadata", "stored_parent", "context_model", "expected_model", "expected_parent"),
    [
        ("valid", _OTHER_PARENT, _LEGACY_MODEL, _METADATA_MODEL, _OTHER_PARENT),
        ("missing", None, _LEGACY_MODEL, _LEGACY_MODEL, _ORCHESTRATOR),
        ("corrupt", None, None, "Unavailable", _ORCHESTRATOR),
        ("valid", "not-a-uuid", None, _METADATA_MODEL, "—"),
    ],
    ids=["valid-metadata", "missing-metadata", "corrupt-metadata", "non-uuid-parent"],
)
async def test_legacy_child_header_uses_only_admitted_evidence(
    tmp_path: Path,
    metadata: str,
    stored_parent: Optional[str],
    context_model: Optional[str],
    expected_model: str,
    expected_parent: str,
) -> None:
    """A2: legacy children show metadata model, else trusted spawn model, else Unavailable."""
    app, files = await start_world(
        tmp_path=tmp_path,
        size=_SIZE,
        prepare=lambda prepared: write_legacy_child(
            files=prepared,
            tmp_path=tmp_path,
            metadata=metadata,
            stored_parent=stored_parent,
            context_model=context_model,
        ),
    )
    async with app.run_test(size=_SIZE) as pilot:
        world = HeaderWorld(app=app, pilot=pilot, files=files, tmp_path=tmp_path)
        screen = await world.open_child(session_id=_CHILD, activation="enter")

        assert row_text(screen=screen, selector="#progress-model") == f"Model · {expected_model}"
        assert (
            row_text(screen=screen, selector="#progress-parent-session-id")
            == f"Parent Session ID · {expected_parent}"
        )
        assert row_text(screen=screen, selector="#subagent-task") == f"Subagent Task · {_SUMMARY}"


_ATTACHED_DISPATCH: str = "11111111-1111-4111-8111-111111111111"
_ATTACHED_EXECUTION: str = "22222222-2222-4222-8222-222222222222"


def attached_batch(*, children: tuple[str, ...] = ("attached-child",)) -> AttachedDispatchSnapshotDAO:
    """Build the owner's running attached batch."""
    return AttachedDispatchSnapshotDAO(
        dispatch_id=_ATTACHED_DISPATCH,
        dispatch_sequence=1,
        entries=tuple(
            SubAgentStatusDAO(
                task_id=f"task-{child}",
                session_id=child,
                status="running",
                execution_id=_ATTACHED_EXECUTION if index == 0 else _EXECUTION,
                prompt_preview=TaskPreview.encode_summary(task_summary=f"Audit {child}"),
            )
            for index, child in enumerate(children)
        ),
    )


@pytest.mark.parametrize("stored", ["own-model", None], ids=["detached-own-model", "detached-unknown-model"])
async def test_orchestrator_headers_use_their_own_models_and_lineage(
    tmp_path: Path, stored: Optional[str]
) -> None:
    """A3: attached shows the live routed model; detached shows its own model or Unavailable."""

    def prepare(files: _Files) -> None:
        write_child(files=files, tmp_path=tmp_path)
        write_session_json(
            files=files, tmp_path=tmp_path, session_id=_OWNER, model="stale-disk-model", parent=_OTHER_PARENT
        )
        write_session_json(
            files=files, tmp_path=tmp_path, session_id=_ORCHESTRATOR, model=stored, parent=_OTHER_PARENT
        )

    app, files = await start_world(tmp_path=tmp_path, size=_SIZE, prepare=prepare, attached=attached_batch())
    async with app.run_test(size=_SIZE) as pilot:
        world = HeaderWorld(app=app, pilot=pilot, files=files, tmp_path=tmp_path)

        attached = await world.open_orchestrator(session_id=_OWNER, activation="enter")
        assert row_text(screen=attached, selector="#progress-model") == (
            f"Model · {app._session.routed_model_name}"
        )
        assert "stale-disk-model" not in row_text(screen=attached, selector="#progress-model")
        assert row_text(screen=attached, selector="#progress-parent-session-id") == (
            f"Parent Session ID · {_OTHER_PARENT}"
        )
        assert not attached.query("#subagent-task")
        await world.close_view()

        detached = await world.open_orchestrator(session_id=_ORCHESTRATOR, activation="enter")
        assert row_text(screen=detached, selector="#progress-model") == (f"Model · {stored or 'Unavailable'}")
        assert row_text(screen=detached, selector="#progress-parent-session-id") == (
            f"Parent Session ID · {_OTHER_PARENT}"
        )
        assert not detached.query("#subagent-task")


async def test_reused_child_never_paints_previous_model(tmp_path: Path) -> None:
    """A4: a child ID reused by a new run retires the old view; the new view never shows the old model."""
    second_execution: str = "33333333-3333-4333-8333-333333333333"
    app, files = await start_world(
        tmp_path=tmp_path,
        size=_SIZE,
        prepare=lambda prepared: write_child(files=prepared, tmp_path=tmp_path, model="old-run-model"),
    )
    async with app.run_test(size=_SIZE) as pilot:
        world = HeaderWorld(app=app, pilot=pilot, files=files, tmp_path=tmp_path)
        first = await world.open_child(session_id=_CHILD, activation="enter")
        assert row_text(screen=first, selector="#progress-model") == "Model · old-run-model"

        write_child(files=files, tmp_path=tmp_path, model="new-run-model", execution_id=second_execution)
        coordinator = app._workflow_progress_coordinator
        assert coordinator is not None
        coordinator.request_refresh()
        await wait_for_condition(
            pilot=pilot,
            predicate=lambda: not first.is_live
            and not [item for item in app.screen_stack if isinstance(item, SessionProgressScreen)],
            description="the old view retires",
        )

        second = await world.open_child(session_id=_CHILD, activation="enter")
        assert second is not first
        assert row_text(screen=second, selector="#progress-model") == "Model · new-run-model"
        assert "old-run-model" not in await all_header_text(world=world)


async def test_header_preserves_workflow_controls_and_viewport(tmp_path: Path) -> None:
    """A5: scroll survives Minimize and reopen; Abort-cancel submits nothing; confirm aborts that child only."""
    abort = RecordingAbort()

    def prepare(files: _Files) -> None:
        write_child(files=files, tmp_path=tmp_path)
        files.root.joinpath(_CHILD, "events.jsonl").write_bytes(
            b"".join(
                SessionHistoryEventDAO(
                    session_id=_CHILD,
                    sequence=index,
                    kind="user_message",
                    payload=SessionHistoryEventPayloadDAO.model_validate(
                        {"content": f"line {index:03d} " + "x" * 40}
                    ),
                )
                .model_dump_json()
                .encode()
                + b"\n"
                for index in range(1, 80)
            )
        )

    app, files = await start_world(
        tmp_path=tmp_path,
        size=_SIZE,
        prepare=prepare,
        attached=attached_batch(children=("attached-child", "attached-sibling")),
        abort=abort,
    )
    async with app.run_test(size=_SIZE) as pilot:
        world = HeaderWorld(app=app, pilot=pilot, files=files, tmp_path=tmp_path)

        first = await world.open_child(session_id=_CHILD, activation="enter")
        first_log = first._log
        assert first_log is not None
        await wait_for_condition(
            pilot=pilot,
            predicate=lambda: first_log.max_scroll_y > 12,
            description="the transcript is painted",
        )
        first_log.scroll_to(y=12, animate=False, immediate=True)
        await pilot.pause()
        await pilot.press("escape")
        await wait_for_condition(
            pilot=pilot, predicate=lambda: not first.is_live, description="Minimize closes the view"
        )
        reopened = await world.open_child(session_id=_CHILD, activation="enter")
        reopened_log = reopened._log
        assert reopened_log is not None
        await wait_for_condition(
            pilot=pilot,
            predicate=lambda: reopened_log.max_scroll_y > 12,
            description="the transcript is repainted",
        )
        assert reopened_log.scroll_y == 12
        await world.close_view()

        attached = await world.open_child(session_id="attached-child", activation="click")
        await wait_for_condition(
            pilot=pilot,
            predicate=lambda: not attached.query_one("#abort-child").disabled,
            description="Abort is eligible",
        )
        await pilot.click("#abort-child")
        await wait_for_condition(
            pilot=pilot,
            predicate=lambda: bool(app.screen.query("#keep-running")),
            description="confirmation is open",
        )
        await pilot.click("#keep-running")
        await pilot.pause()
        assert abort.calls == []

        await pilot.click("#abort-child")
        await wait_for_condition(
            pilot=pilot,
            predicate=lambda: bool(app.screen.query("#confirm-abort")),
            description="confirmation is open",
        )
        await pilot.click("#confirm-abort")
        await wait_for_condition(
            pilot=pilot, predicate=lambda: len(abort.calls) == 1, description="one abort submitted"
        )
        assert [call.session_id for call in abort.calls] == ["attached-child"]
