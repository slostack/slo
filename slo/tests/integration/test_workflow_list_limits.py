"""Workflow list limits through the real ``SloTUI`` (spec 123).

Each journey drives the production path: the session's attached batch supplier,
the real ``DetachedWorkflowAppService``, the single ``WorkflowProgressCoordinator``,
``WorkflowProgressComponent`` and its ``WorkflowListProjector``. Only the clock
that ages completed workflows and the visualizer process boundary are injected.
Every file lives below ``tmp_path``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from uuid import UUID

import pytest
from textual.pilot import Pilot
from textual.widgets import Input

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.history.dao import SidebarSessionDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.orchestrator.dao import AttachedDispatchSnapshotDAO, SubAgentStatusDAO
from src.channels.dao import ChannelMessageDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.tui.components.agent_composer.component import AgentComposerComponent
from src.tui.components.workflow_progress.component import WorkflowProgressComponent
from src.tui.components.workflow_progress.list_projection import (
    FINISHED_SUB_AGENT_GRACE_SECONDS,
    FINISHED_WORKFLOW_GRACE_SECONDS,
    WorkflowListProjector,
)
from src.tui.widgets.sub_agent_fleet_panel import SubAgentFleetPanel
from src.tui.widgets.sub_agent_fleet_row import SubAgentFleetRow
from src.tui.workflows.dao import SubAgentCountsDAO, WorkflowSessionKeyDAO, WorkflowSessionRowDAO
from src.tui.workflows.session_progress_screen import SessionProgressScreen
from tests.integration.test_workflow_visibility_slice import workflow_credentials  # noqa: F401
from tests.tui.authentication._painted_output import wait_for_condition
from tests.tui.test_prompt_input_rules import _submit_prompt
from tests.tui.test_visualizer_theme import RecordingTerminal
from tests.tui.test_workflow_list_projection import _ManualClock
from tests.tui.test_workflow_session_list import _ListApp, _painted_text, _refresh, _settle

_FIRST_DISPATCH: str = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
_SECOND_DISPATCH: str = "5d6e7f80-9a1b-4c2d-8e3f-405162738495"


@dataclass
class _LimitsUI:
    """One mounted app with its batch supplier, clock and requested visualizers."""

    app: _ListApp
    pilot: Pilot[None]
    clock: _ManualClock
    visualized: list[str] = field(default_factory=list)
    sidebar_id: str = ""

    @property
    def owner(self) -> str:
        """Return the attached orchestrator session id."""
        return self.app._session.session_id

    @property
    def panel(self) -> SubAgentFleetPanel:
        """Return the single session panel."""
        return self.app.query_one(SubAgentFleetPanel)

    def painted_rows(self) -> tuple[SubAgentFleetRow, ...]:
        """Return the mounted row widgets in display order."""
        return tuple(self.panel.query(SubAgentFleetRow))

    def rows(self) -> tuple[WorkflowSessionRowDAO, ...]:
        """Return the painted rows' data in display order."""
        return tuple(widget.row for widget in self.painted_rows())

    def session_ids(self) -> list[str]:
        """Return the painted rows' session ids in display order."""
        return [row.key.session_id for row in self.rows()]

    def row_widget(self, *, session_id: str) -> SubAgentFleetRow:
        """Return the mounted row for one session id.

        Args:
            session_id (str): Row session id.

        Returns:
            SubAgentFleetRow: The painted row whose key has that session id.
        """
        return next(widget for widget in self.painted_rows() if widget.row.key.session_id == session_id)

    def publish(self, *, statuses: Mapping[str, str], dispatch_id: str = _FIRST_DISPATCH) -> None:
        """Replace the attached batch with one child per session id and status.

        Args:
            statuses (Mapping[str, str]): Child session id to lifecycle status, in order.
            dispatch_id (str, optional): Batch identity. Defaults to the first dispatch.
        """
        sequence: int = 1 if dispatch_id == _FIRST_DISPATCH else 2
        self.app.supplier.snapshot = AttachedDispatchSnapshotDAO(
            dispatch_id=dispatch_id,
            dispatch_sequence=sequence,
            entries=tuple(
                SubAgentStatusDAO(
                    task_id=f"task-{session_id}",
                    session_id=session_id,
                    status=status,  # type: ignore[arg-type]
                    prompt_preview=f"Task summary v1: work of {session_id}",
                )
                for session_id, status in statuses.items()
            ),
        )

    async def refresh(self) -> None:
        """Run one coordinator refresh, the same one the five-second timer requests."""
        await _refresh(app=self.app, pilot=self.pilot)

    async def command(self, *, text: str) -> None:
        """Type one slash command into the prompt and let its refresh paint.

        Args:
            text (str): Slash command line, for example ``/workflows tui dismiss``.
        """
        await _submit_prompt(app=self.app, pilot=self.pilot, text=text)
        await _settle(app=self.app, pilot=self.pilot)

    def progress_screens(self) -> list[SessionProgressScreen]:
        """Return every progress view on the screen stack."""
        return [screen for screen in self.app.screen_stack if isinstance(screen, SessionProgressScreen)]

    async def opened_composer(self, *, key: WorkflowSessionKeyDAO) -> AgentComposerComponent:
        """Wait until one agent's progress dialog is on top and return its message composer.

        Args:
            key (WorkflowSessionKeyDAO): Row key the dialog must show.

        Returns:
            AgentComposerComponent: The dialog's composer.
        """
        await wait_for_condition(
            pilot=self.pilot,
            predicate=lambda: [screen.key for screen in self.progress_screens()] == [key]
            and bool(self.app.screen.query(AgentComposerComponent)),
            description=f"the progress dialog of {key.session_id} opens with its composer",
        )
        return self.app.screen.query_one(AgentComposerComponent)


@asynccontextmanager
async def _limits_ui(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_sidebar: bool = False,
    channel_gateway: Optional[ChannelGateway] = None,
    visualizer_launcher: Optional[Callable[..., bool]] = None,
) -> AsyncIterator[_LimitsUI]:
    """Mount the real app with a test clock in the list projector.

    Args:
        tmp_path (Path): Test-owned directory.
        monkeypatch (pytest.MonkeyPatch): Disables auto-visualize.
        with_sidebar (bool, optional): Store one finished sidebar of the primary session in
            real history below ``tmp_path`` before mounting. Defaults to False.
        channel_gateway (Optional[ChannelGateway], optional): Real message queue below
            ``tmp_path``; the app's own default when None. Defaults to None.
        visualizer_launcher (Optional[Callable[..., bool]], optional): Visualizer launcher that
            replaces the built-in one, which records into ``visualized``. Defaults to None.

    Yields:
        _LimitsUI: Mounted app whose first snapshot is empty.
    """
    clock: _ManualClock = _ManualClock()
    visualized: list[str] = []

    def launch_visualizer(*, parent_session_id: str, theme_name: Optional[str]) -> bool:
        """Record the request at the process boundary instead of opening a window.

        Args:
            parent_session_id (str): Orchestrator whose visualizer was requested.
            theme_name (Optional[str]): Theme the command would name; not recorded.

        Returns:
            bool: Always True, as a successful launch.
        """
        visualized.append(parent_session_id)
        return True

    monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="0")
    history_root: Optional[Path] = tmp_path / "history" if with_sidebar else None
    app: _ListApp = _ListApp(
        workdir=tmp_path,
        history_root=history_root,
        visualizer_launcher=visualizer_launcher or launch_visualizer,
        workflow_list_projector=WorkflowListProjector(clock=clock),
        channel_gateway=channel_gateway,
    )
    sidebar_id: str = (
        await _store_sidebar(
            history_root=history_root, parent_session_id=app._session.session_id, workdir=tmp_path
        )
        if history_root is not None
        else ""
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(app=app, pilot=pilot)
        yield _LimitsUI(app=app, pilot=pilot, clock=clock, visualized=visualized, sidebar_id=sidebar_id)


async def test_finished_rows_leave_the_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B1, B2: a completed sub-agent leaves after 5 seconds; a completed workflow after 30 seconds."""
    async with _limits_ui(tmp_path=tmp_path, monkeypatch=monkeypatch) as ui:
        ui.publish(statuses={"child-a": "running", "child-b": "running"})
        await ui.refresh()
        assert ui.session_ids() == [ui.owner, "child-a", "child-b"]

        ui.publish(statuses={"child-a": "completed", "child-b": "running"})
        await ui.refresh()
        assert ui.session_ids() == [ui.owner, "child-a", "child-b"]

        ui.clock.advance(seconds=FINISHED_SUB_AGENT_GRACE_SECONDS)
        await ui.refresh()
        assert ui.session_ids() == [ui.owner, "child-b"]

        ui.publish(statuses={"child-a": "completed", "child-b": "completed"})
        await ui.refresh()
        assert ui.session_ids() == [ui.owner, "child-b"]

        ui.clock.advance(seconds=FINISHED_SUB_AGENT_GRACE_SECONDS)
        await ui.refresh()
        assert [(row.key.session_id, row.status) for row in ui.rows()] == [(ui.owner, "completed")]

        ui.clock.advance(seconds=FINISHED_WORKFLOW_GRACE_SECONDS - FINISHED_SUB_AGENT_GRACE_SECONDS - 0.5)
        await ui.refresh()
        assert ui.session_ids() == [ui.owner]

        ui.clock.advance(seconds=0.5)
        await ui.refresh()
        assert ui.session_ids() == []
        assert ui.app.query_one(WorkflowProgressComponent).display is False
        assert ui.app.focused is ui.app._input


@pytest.mark.parametrize(argnames="activation", argvalues=["enter", "click"])
async def test_sixth_sub_agent_switches_to_one_summary_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, activation: str
) -> None:
    """B4-B7: the sixth unfinished sub-agent collapses the workflow to one line that opens its dialog."""
    async with _limits_ui(tmp_path=tmp_path, monkeypatch=monkeypatch) as ui:
        five: dict[str, str] = {f"child-{index}": "running" for index in range(5)}
        ui.publish(statuses={**five, "child-done": "completed"})
        await ui.refresh()
        assert ui.session_ids() == [ui.owner, *five, "child-done"]

        ui.publish(statuses={**five, "child-5": "pending", "child-done": "completed", "child-bad": "failed"})
        await ui.refresh()
        summary: WorkflowSessionRowDAO
        [summary] = ui.rows()
        assert summary.key.session_id == ui.owner
        assert summary.sub_agent_counts == SubAgentCountsDAO(running=5, queued=1, done=1, failed=1)
        expected_label: str = "5 sub-agents running · 1 queued · 1 done · 1 failed"
        assert expected_label in _painted_text(app=ui.app, widget=ui.row_widget(session_id=ui.owner))
        assert ui.visualized == []

        ui.publish(statuses={"child-0": "running", "child-1": "running", "child-done": "completed"})
        await ui.refresh()
        [summary] = ui.rows()
        assert summary.sub_agent_counts == SubAgentCountsDAO(running=2, done=1)

        if activation == "click":
            await ui.pilot.click(ui.row_widget(session_id=ui.owner))
        else:
            ui.panel.focus_sessions()
            await ui.pilot.press("enter")
        await wait_for_condition(
            pilot=ui.pilot,
            predicate=lambda: [screen.key for screen in ui.progress_screens()] == [summary.key],
            description="the summary line opens its orchestrator's progress dialog",
        )
        await _settle(app=ui.app, pilot=ui.pilot)
        assert ui.visualized == []


async def test_ctrl_g_opens_the_visualizer_in_the_chosen_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """124 A2: after /theme, Ctrl+G on the summary line names that theme for that workflow."""
    terminal: RecordingTerminal = RecordingTerminal()
    async with _limits_ui(tmp_path=tmp_path, monkeypatch=monkeypatch, visualizer_launcher=terminal) as ui:
        ui.publish(statuses={f"child-{index}": "running" for index in range(6)})
        await ui.refresh()
        assert ui.session_ids() == [ui.owner]

        await ui.command(text="/theme")
        ui.panel.focus_sessions()
        await ui.pilot.press("ctrl+g")
        await wait_for_condition(
            pilot=ui.pilot,
            predicate=lambda: bool(terminal.commands),
            description="Ctrl+G starts the visualizer command",
        )
        await _settle(app=ui.app, pilot=ui.pilot)

        [command] = terminal.commands
        assert f'visualize --session {ui.owner} --follow --theme slo-default"' in command


async def test_message_reaches_a_sub_agent_of_a_summarized_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From one summary line, the operator opens the orchestrator, then messages one of six sub-agents."""
    gateway: ChannelGateway = ChannelGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    async with _limits_ui(tmp_path=tmp_path, monkeypatch=monkeypatch, channel_gateway=gateway) as ui:
        sub_agents: list[str] = [f"child-{index}" for index in range(6)]
        recipient_id: UUID = channel_participant_id_for_session(session_id="child-1")
        # A running sub-agent registers itself; here only its queue identity is needed.
        await gateway.register_agent(session_id=recipient_id, name="child-1")
        ui.publish(statuses=dict.fromkeys(sub_agents, "running"))
        await ui.refresh()
        summary: WorkflowSessionRowDAO
        [summary] = ui.rows()

        ui.panel.focus_sessions()
        await ui.pilot.press("enter")
        orchestrator_composer: AgentComposerComponent = await ui.opened_composer(key=summary.key)
        assert orchestrator_composer.target_agent_id == channel_participant_id_for_session(
            session_id=ui.owner
        )
        await ui.pilot.press("escape")
        await wait_for_condition(
            pilot=ui.pilot, predicate=lambda: not ui.progress_screens(), description="the dialog closes"
        )

        await ui.pilot.press("right")
        await wait_for_condition(
            pilot=ui.pilot,
            predicate=lambda: ui.session_ids() == [ui.owner, *sub_agents],
            description="the sub-agents are listed below their summary line",
        )
        await ui.pilot.press("down", "down", "enter")
        composer: AgentComposerComponent = await ui.opened_composer(
            key=ui.row_widget(session_id="child-1").row.key
        )
        await ui.pilot.click(composer.query_one("#agent-composer-input", Input))
        await ui.pilot.press(*"stop", "enter")

        await wait_for_condition(
            pilot=ui.pilot,
            predicate=lambda: not composer.submission_outstanding
            and composer.query_one("#agent-composer-input", Input).value == "",
            description="the composer has sent the message",
        )
        stored_messages: list[ChannelMessageDAO] = await gateway.list_pending_inbound_messages(
            recipient_id=recipient_id
        )
        assert [message.message_contents for message in stored_messages] == ["stop"]
        assert ui.visualized == []


async def test_next_workflow_starts_in_the_list_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B6: the summary view ends once no workflow is live; the next batch is listed row by row."""
    async with _limits_ui(tmp_path=tmp_path, monkeypatch=monkeypatch) as ui:
        ui.publish(statuses={f"child-{index}": "running" for index in range(6)})
        await ui.refresh()
        assert ui.session_ids() == [ui.owner]

        ui.publish(statuses={f"child-{index}": "completed" for index in range(6)})
        await ui.refresh()
        ui.clock.advance(seconds=FINISHED_WORKFLOW_GRACE_SECONDS)
        await ui.refresh()
        assert ui.session_ids() == []

        ui.publish(statuses={"next-a": "running", "next-b": "pending"}, dispatch_id=_SECOND_DISPATCH)
        await ui.refresh()
        assert ui.session_ids() == [ui.owner, "next-a", "next-b"]
        assert all(row.sub_agent_counts is None for row in ui.rows())


async def test_open_progress_view_survives_its_sub_agent_finishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B10: hiding a completed row never closes the progress view that shows it."""
    async with _limits_ui(tmp_path=tmp_path, monkeypatch=monkeypatch) as ui:
        ui.publish(statuses={"child-a": "running", "child-b": "running"})
        await ui.refresh()
        await ui.pilot.click(ui.row_widget(session_id="child-a"))
        await _settle(app=ui.app, pilot=ui.pilot)
        view: SessionProgressScreen
        [view] = ui.progress_screens()
        key: WorkflowSessionKeyDAO = view.key

        ui.publish(statuses={"child-a": "completed", "child-b": "running"})
        await ui.refresh()
        ui.clock.advance(seconds=FINISHED_SUB_AGENT_GRACE_SECONDS)
        await ui.refresh()

        assert ui.session_ids() == [ui.owner, "child-b"]
        assert ui.progress_screens() == [view]
        assert ui.app.screen is view and view.key == key


async def _store_sidebar(*, history_root: Path, parent_session_id: str, workdir: Path) -> str:
    """Write one finished sidebar of the primary session into the real history store.

    Args:
        history_root (Path): History root below ``tmp_path``.
        parent_session_id (str): Primary session that owns the sidebar.
        workdir (Path): Session working directory.

    Returns:
        str: The sidebar session id.
    """
    store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=history_root)
    sidebar_id: str = "sidebar-question"
    await store.ensure_session(
        session_id=sidebar_id,
        workdir=workdir,
        model_name="claude-sonnet-4-6",
        parent_session_id=parent_session_id,
        session_role="headless",
        sidebar=SidebarSessionDAO(
            sidebar_subject="Where do the columns come from?", reasoning_level="medium"
        ),
    )
    await store.finalize_sidebar_session(
        session_id=sidebar_id, parent_session_id=parent_session_id, status="completed"
    )
    return sidebar_id


async def test_sidebar_that_ended_earlier_is_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored sidebar the service knows stays out of the list and summary views."""
    async with _limits_ui(tmp_path=tmp_path, monkeypatch=monkeypatch, with_sidebar=True) as ui:
        ui.publish(statuses={"child-a": "running", "child-b": "running"})
        await ui.refresh()
        service = ui.app._workflow_app_service
        assert service is not None
        assert ui.sidebar_id in [row.key.session_id for row in service.current_list_snapshot().rows]
        assert ui.session_ids() == [ui.owner, "child-a", "child-b"]

        ui.publish(statuses={f"child-{index}": "running" for index in range(6)})
        await ui.refresh()
        assert ui.session_ids() == [ui.owner]


async def test_retained_batch_summary_line_opens_that_batch_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit D4: a retained batch's summary line says so and opens that batch's progress view."""
    async with _limits_ui(tmp_path=tmp_path, monkeypatch=monkeypatch) as ui:
        ui.publish(statuses={f"child-{index}": "running" for index in range(6)})
        await ui.refresh()
        ui.publish(statuses={f"child-{index}": "completed" for index in range(6)})
        await ui.refresh()
        await ui.command(text="/workflows tui dismiss")
        ui.publish(statuses={f"next-{index}": "running" for index in range(6)}, dispatch_id=_SECOND_DISPATCH)
        await ui.refresh()
        await ui.command(text="/workflows tui show")

        summary_lines: tuple[WorkflowSessionRowDAO, ...] = ui.rows()
        assert [(row.key.attached_dispatch_id, row.retained_batch) for row in summary_lines] == [
            (_SECOND_DISPATCH, False),
            (_FIRST_DISPATCH, True),
        ]
        current_line: SubAgentFleetRow
        retained_line: SubAgentFleetRow
        current_line, retained_line = ui.painted_rows()
        assert "[retained batch]" not in _painted_text(app=ui.app, widget=current_line)
        assert "[retained batch] 6 done" in _painted_text(app=ui.app, widget=retained_line)

        await ui.pilot.click(retained_line)
        await wait_for_condition(
            pilot=ui.pilot,
            predicate=lambda: [screen.key for screen in ui.progress_screens()] == [retained_line.row.key],
            description="the retained summary line opens its own batch's progress view",
        )
        assert ui.visualized == []
