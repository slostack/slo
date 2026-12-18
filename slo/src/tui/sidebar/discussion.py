"""SidebarDiscussion — the one mounted owner of a live sidebar (118.a.2 §4, Changes 3 and 6).

A sidebar is a second ``SloAgentSession`` running as retained asyncio tasks in the TUI
process. This owner holds the single slot per primary, admits starts and questions
synchronously, runs the model work in the background, and ends it: seal first, then
abort, join and finalize. Key and message handlers only schedule; they never await
storage, model work or the primary run.

The owner talks to the UI only through the consumer-owned ``SidebarViewPort``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from functools import partial
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Optional, Protocol
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from config.logger import log_error
from src.agents.slo_agent.channel_delivery.boundary_inbox import OPERATOR_SENDER_LABEL
from src.agents.slo_agent.channel_delivery.poller import ChannelPoller
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.model_catalog.service import ModelPreparationRequiredError
from src.agents.slo_agent.history.dao import (
    HistoryObservationWindowDAO,
    SessionHistoryEventDAO,
    SessionHistoryMetadataDAO,
    SidebarSessionDAO,
    TURN_TERMINAL_EVENT_KINDS,
)
from src.agents.slo_agent.history.transcript import ReplayEntryProjector, TranscriptEntryDAO
from src.agents.slo_agent.history.sidebar_context import SidebarContext, SidebarOpeningDAO
from src.agents.slo_agent.history.store_protocol import SessionHistoryStoreProtocol
from src.agents.slo_agent.orchestrator.task_preview import TaskPreview
from src.agents.slo_agent.sessions.dao import SidebarModelDAO, SidebarRequestDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.slo_agent.unexecuted_tool_calls import UnexecutedToolCalls
from src.channels.gateway import ChannelGateway
from src.channels.dao import ChannelMessageDAO, NewMessageDAO
from src.channels.errors import RecipientClosedError, UnknownParticipantError
from src.tui.sidebar.dao import SidebarAnswerDAO
from src.tui.sidebar.prompt_queue import SidebarPromptQueue
from src.tui.sidebar.turn_runner import SidebarTurnRunner
from src.tui.sidebar.errors import (
    SIDEBAR_DELIVERY_NOTICES,
    SIDEBAR_UNBOUND_HINT,
    SidebarAdmissionError,
    SidebarDeliveryError,
)
from src.tui.sidebar.display_sink import SidebarDisplaySink
from src.tui.sidebar.workflow_observation import SidebarWorkflowObservation
from src.tui.workflows.dao import (
    SessionProgressHeaderDAO,
    SessionProgressSnapshotDAO,
    SidebarMode,
    SidebarPhase,
    SidebarViewDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
)
from src.tui.workflows.session_progress_screen import SIDEBAR_PREPARING_NOTICE

if TYPE_CHECKING:
    from src.tui.workflow_visualizer_loader import WorkflowVisualizerLoader
    from src.tui.workflows.service import DetachedWorkflowAppService

__all__ = [
    "SIDEBAR_ABORT_GRACE_SECONDS",
    "SidebarDeliveryChannel",
    "SidebarDiscussion",
    "SidebarViewPort",
]

SIDEBAR_ABORT_GRACE_SECONDS: float = 2.0
"""How long the finalizer lets an aborted sidebar run settle before it cancels the task."""

SIDEBAR_FINALIZE_FAILED_NOTICE: str = "Sidebar could not be finalized; it stays sealed."
SIDEBAR_UNEXECUTED_TOOL_CALLS_HINT: str = "This answer contains tool calls that never ran."
SIDEBAR_START_FAILED_NOTICE: str = "Sidebar could not start."
SIDEBAR_CONTEXT_UNAVAILABLE_NOTICE: str = "Primary context unavailable; using subject and excerpt."

SIDEBAR_SEND_RETENTION: timedelta = timedelta(days=30)
"""How long the queue keeps a row, and so how long a retry may reuse its envelope."""

_OPEN_WORKFLOWS_HINT: str = "Ongoing workflow tasks"


def _running_workflows_notice(*, count: int) -> str:
    """Return the notice shown when a sidebar ends with ``count`` workflows still running."""
    if count == 1:
        return f"1 workflow is still running. Open it from {_OPEN_WORKFLOWS_HINT}."
    return f"{count} workflows are still running. Open them from {_OPEN_WORKFLOWS_HINT}."


_ApprovalState = Literal["sending", "queued", "accepted", "cancelled", "unconfirmed", "refused"]
_ACCEPTING_PHASES: frozenset[str] = frozenset({"ready", "answering", "stopping"})
"""Phases in which Enter sends: a question to ask, or a message for the running turn."""
SIDEBAR_SEND_MAX_CHARACTERS: int = 65_536
"""Largest queue message body; the attribution line counts toward it, and so does a typed question."""
_SEND_NOTICES: dict[str, str] = {
    "queued": "Queued for parent",
    "accepted": "Accepted by parent",
    "cancelled": "Send cancelled",
    "unconfirmed": "Send not confirmed",
    "refused": "Send refused: message ID conflict",
}


class SidebarDeliveryChannel(Protocol):
    """Consumer-owned seam to the parent's channel queue, bound to one TUI channel adapter."""

    def build_sidebar_prompt(self, *, parent_session_id: str, message_id: UUID, text: str) -> NewMessageDAO:
        """Build the one envelope of an approval; performs no I/O."""
        ...

    async def send_sidebar_prompt(self, *, new: NewMessageDAO) -> ChannelMessageDAO:
        """Queue the envelope, refusing a stored row that differs from it."""
        ...

    async def find_sidebar_prompt(self, *, new: NewMessageDAO) -> Optional[ChannelMessageDAO]:
        """Look up the stored row of the envelope without writing."""
        ...


class SidebarViewPort(Protocol):
    """Consumer-owned seam through which the owner reaches the mounted UI."""

    def is_sidebar_binding_current(self) -> bool:
        """Return whether the owner's primary is still the app's selected session."""
        ...

    def open_sidebar_view(self, *, key: WorkflowSessionKeyDAO) -> bool:
        """Open the shared progress modal on ``key`` at once; return whether it was accepted."""
        ...

    def request_sidebar_refresh(self) -> None:
        """Ask for one coalesced modal refresh of the sidebar's status; never awaits."""
        ...

    def push_sidebar_state(
        self, *, key: WorkflowSessionKeyDAO, phase: SidebarPhase, waiting_messages: int, serial: int
    ) -> None:
        """Hand the open view of ``key`` the sidebar's phase at once, so its keys never act on an old one."""
        ...

    def restore_sidebar_draft(self, *, key: WorkflowSessionKeyDAO, text: str) -> None:
        """Put ``text`` back in the editor of the view of ``key``, above any draft already there."""
        ...

    async def begin_sidebar_turn(self, *, key: WorkflowSessionKeyDAO, text: str) -> None:
        """Show the operator's text and the activity line in the view of ``key``, if one is open."""
        ...

    async def present_sidebar_event(self, *, key: WorkflowSessionKeyDAO, event: AgentStreamEventDAO) -> None:
        """Paint one live event in the view of ``key``, if one is open; history already has it."""
        ...

    async def present_sidebar_note(self, *, key: WorkflowSessionKeyDAO, text: str) -> None:
        """Write one workflow note line into the view of ``key``, if one is open."""
        ...

    async def end_sidebar_turn(
        self, *, key: WorkflowSessionKeyDAO, outcome: TurnOutcomeDAO, failure_already_shown: bool
    ) -> None:
        """End the turn in the view of ``key``, if one is open, and tell it the sidebar's new status."""
        ...

    def close_sidebar_view(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Dismiss the view of ``key`` and focus the primary prompt, synchronously."""
        ...

    def show_sidebar_notice(self, *, message: str) -> None:
        """Show one fixed local notice; nothing is written to the transcript."""
        ...

    def sidebar_delivery_channel(self) -> Optional[SidebarDeliveryChannel]:
        """Return the live channel binding of the selected session, or ``None`` when it has none."""
        ...

    def attach_sidebar_capabilities(self, *, session: SloAgentSession, gateway: ChannelGateway) -> None:
        """Give the sidebar session its own confirmation gate and the main session's tools; no I/O."""
        ...

    async def open_sidebar_gateway(self) -> ChannelGateway:
        """Return the app's open gateway, opening the default one first when needed.

        Raises:
            SidebarAdmissionError: ``queue_unavailable`` when the queue cannot be opened.
        """
        ...

    def sidebar_channel_id(self) -> UUID:
        """Return the app's TUI channel id; valid after ``open_sidebar_gateway`` succeeded."""
        ...


class _SendOffer(NamedTuple):
    """What the modal may offer for the latest answer: an action bound to one turn, or the unbound hint."""

    action: Literal["none", "send", "retry"] = "none"
    turn_id: Optional[str] = None
    unbound: bool = False
    hint: Optional[str] = None


class _Approval:
    """One operator approval: the frozen envelope, its delivery state and the task delivering it."""

    def __init__(self, *, answer: SidebarAnswerDAO, new: NewMessageDAO) -> None:
        """Reserve the approval before any send is attempted.

        Args:
            answer (SidebarAnswerDAO): The reviewed answer this approval authorizes.
            new (NewMessageDAO): Frozen envelope; retry reuses it unchanged.
        """
        self.answer: SidebarAnswerDAO = answer
        self.new: NewMessageDAO = new
        self.state: _ApprovalState = "sending"
        self.task: Optional[asyncio.Task[None]] = None

    def is_unresolved(self) -> bool:
        """Return whether the approval is in flight or waits for a retry."""
        return self.state in {"sending", "unconfirmed"}


class _LiveSidebar:
    """Mutable state of the one sidebar this owner runs; private to the owner."""

    def __init__(
        self, *, key: WorkflowSessionKeyDAO, request: SidebarRequestDAO, model: SidebarModelDAO
    ) -> None:
        """Start in ``preparing`` with nothing built.

        Args:
            key (WorkflowSessionKeyDAO): Sidebar key (``source="sidebar"``, parent = primary).
            request (SidebarRequestDAO): Subject and excerpt the operator asked about.
            model (SidebarModelDAO): Route and reasoning pinned at start.
        """
        self.key: WorkflowSessionKeyDAO = key
        self.request: SidebarRequestDAO = request
        self.model: SidebarModelDAO = model
        self.phase: SidebarPhase = "preparing"
        self.sealed: bool = False
        self.session: Optional[SloAgentSession] = None
        self.queue: Optional[SidebarPromptQueue] = None
        self.turn_begun: bool = False
        self.history_created: bool = False
        self.startup_failed: bool = False
        self.work: Optional[asyncio.Task[None]] = None
        self.stop_task: Optional[asyncio.Task[None]] = None
        self.waiting_messages: int = 0
        self.prompt_starting: bool = False
        self.send_order: asyncio.Lock = asyncio.Lock()
        self.finalizer: Optional[asyncio.Task[None]] = None
        self.created_at: datetime = datetime.now(timezone.utc)
        self.channel: Optional[SidebarDeliveryChannel] = None
        self.latest_answer: Optional[SidebarAnswerDAO] = None
        self.approvals: dict[str, _Approval] = {}


class _BoundPresenter:
    """The ``SidebarTurnPresenter`` of one live sidebar; delegates to its owner."""

    def __init__(self, *, owner: "SidebarDiscussion", sidebar: _LiveSidebar) -> None:
        """Bind the owner and the sidebar whose turns are presented."""
        self._owner: "SidebarDiscussion" = owner
        self._sidebar: _LiveSidebar = sidebar

    async def begin_turn(self, *, text: str) -> None:
        """A turn started with this prompt text."""
        await self._owner._begin_turn(sidebar=self._sidebar, text=text)

    async def present_event(self, *, event: AgentStreamEventDAO) -> None:
        """One live event of the running turn."""
        await self._owner._present_event(sidebar=self._sidebar, event=event)

    async def end_turn(self, *, outcome: TurnOutcomeDAO, failure_already_shown: bool) -> None:
        """The turn ended."""
        await self._owner._end_turn(
            sidebar=self._sidebar, outcome=outcome, failure_already_shown=failure_already_shown
        )


class SidebarDiscussion:
    """Own, run and end the one live sidebar of a primary session."""

    def __init__(
        self,
        *,
        session: SloAgentSession,
        port: SidebarViewPort,
        workflow_observation: Optional[SidebarWorkflowObservation] = None,
    ) -> None:
        """Bind the primary and the UI seam; no work starts.

        Args:
            session (SloAgentSession): The primary this owner serves; never written to.
            port (SidebarViewPort): UI seam implemented by the app.
            workflow_observation (Optional[SidebarWorkflowObservation]): Lists the workflows each
                sidebar launched; ``None`` lists none. Closed with this owner. Defaults to None.
        """
        self._workflow_observation: Optional[SidebarWorkflowObservation] = workflow_observation
        self._session: SloAgentSession = session
        self._port: SidebarViewPort = port
        self._live: Optional[_LiveSidebar] = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed: bool = False
        self._stored: dict[str, SessionHistoryMetadataDAO] = {}
        self._stored_listed: bool = False
        self._loader: Optional["WorkflowVisualizerLoader"] = None
        self._status_serial: int = 0

    # ---- admission (synchronous, no I/O) -------------------------------------

    def start_sidebar(self, *, sidebar_request: SidebarRequestDAO) -> WorkflowSessionKeyDAO:
        """Admit a sidebar, open its modal at once, then start the retained background task.

        Args:
            sidebar_request (SidebarRequestDAO): Parsed subject and optional excerpt.

        Returns:
            WorkflowSessionKeyDAO: The new sidebar's key.

        Raises:
            SidebarAdmissionError: One of the first six refusal reasons, checked in order.
        """
        self._require_startable()
        sidebar: _LiveSidebar = self._reserve_slot(sidebar_request=sidebar_request)
        if not self._port.open_sidebar_view(key=sidebar.key):
            self._live = None
            raise SidebarAdmissionError(reason="view_unavailable")
        sidebar.work = self._retain(coroutine=self._run_start(sidebar=sidebar))
        return sidebar.key

    def _require_startable(self) -> None:
        """Raise the first matching refusal among the five checks that precede the view."""
        session: SloAgentSession = self._session
        if self._closed or not self._port.is_sidebar_binding_current():
            raise SidebarAdmissionError(reason="stale_binding")
        if not self._is_canonical_uuid(value=session.session_id):
            raise SidebarAdmissionError(reason="parent_not_canonical")
        if session.preparation_status != "ready":
            raise SidebarAdmissionError(reason="not_ready")
        if session.history_store is None:
            raise SidebarAdmissionError(reason="history_disabled")
        if self._live is not None:
            raise SidebarAdmissionError(reason="busy")

    @staticmethod
    def _is_canonical_uuid(*, value: str) -> bool:
        """Return whether ``value`` is a lowercase, hyphenated UUID."""
        try:
            return str(UUID(value)) == value
        except ValueError:
            return False

    def _reserve_slot(self, *, sidebar_request: SidebarRequestDAO) -> _LiveSidebar:
        """Capture the pinned model synchronously and publish the provisional sidebar."""
        try:
            model: SidebarModelDAO = self._session.capture_sidebar_model()
        except Exception:  # noqa: BLE001 - an unreadable route means the primary is not ready
            log_error(msg="sidebar_capture_model_failed")
            raise SidebarAdmissionError(reason="not_ready") from None
        key: WorkflowSessionKeyDAO = WorkflowSessionKeyDAO(
            source="sidebar", orchestrator_session_id=self._session.session_id, session_id=str(uuid4())
        )
        sidebar: _LiveSidebar = _LiveSidebar(key=key, request=sidebar_request, model=model)
        sidebar.channel = self._port.sidebar_delivery_channel()
        self._live = sidebar
        return sidebar

    def submit_sidebar_prompt(self, *, key: WorkflowSessionKeyDAO, text: str) -> None:
        """Schedule one local question; never awaits.

        Args:
            key (WorkflowSessionKeyDAO): Sidebar the question is addressed to.
            text (str): The operator's question; it joins a running turn or starts one.

        Raises:
            SidebarAdmissionError: ``stale_binding``, ``not_ready`` or ``invalid_local_question``.
        """
        sidebar: Optional[_LiveSidebar] = self._live
        if sidebar is None or sidebar.key != key or sidebar.sealed or self._closed:
            raise SidebarAdmissionError(reason="stale_binding")
        if sidebar.phase not in _ACCEPTING_PHASES:
            raise SidebarAdmissionError(reason="not_ready")
        if not text.strip() or len(text) > SIDEBAR_SEND_MAX_CHARACTERS:
            raise SidebarAdmissionError(reason="invalid_local_question")
        joins_running_turn: bool = sidebar.phase != "ready"
        stop_task: Optional[asyncio.Task[None]] = sidebar.stop_task if sidebar.phase == "stopping" else None
        if joins_running_turn:
            sidebar.waiting_messages += 1
        else:
            sidebar.phase = "answering"
            sidebar.prompt_starting = True
        self._announce_status()
        sidebar.work = self._retain(
            coroutine=self._run_question(
                sidebar=sidebar, question=text, waiting=joins_running_turn, stop_task=stop_task
            )
        )

    def stop_sidebar_turn(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Stop the running turn and keep the sidebar open; schedules the work and never awaits.

        Args:
            key (WorkflowSessionKeyDAO): Sidebar whose turn stops; a stopped, idle or other one is ignored.
        """
        sidebar: Optional[_LiveSidebar] = self._live
        if sidebar is None or sidebar.key != key or sidebar.sealed or self._closed:
            return
        if sidebar.phase != "answering":
            return
        sidebar.phase = "stopping"
        sidebar.waiting_messages = 0
        sidebar.prompt_starting = False
        self._announce_status()
        sidebar.stop_task = self._retain(
            coroutine=self._stop_turn(sidebar=sidebar, pending_send=sidebar.work)
        )

    def end_sidebar(self, *, key: WorkflowSessionKeyDAO) -> None:
        """Seal the sidebar, dismiss its view and focus the primary now; finalize in the background.

        Args:
            key (WorkflowSessionKeyDAO): Sidebar to end; any other key is ignored.
        """
        sidebar: Optional[_LiveSidebar] = self._live
        if sidebar is None or sidebar.key != key:
            return
        self._seal_and_schedule_finalizer(sidebar=sidebar)
        self._port.close_sidebar_view(key=key)

    # ---- reads ---------------------------------------------------------------

    def sidebar_mode_for(self, *, key: WorkflowSessionKeyDAO) -> Optional[SidebarMode]:
        """Return ``live`` for the open sidebar, ``history`` for any other listed one, else ``None``."""
        live: Optional[_LiveSidebar] = self._live
        if live is not None and live.key == key:
            return "history" if live.sealed else "live"
        if self._is_stored_here(key=key):
            return "history"
        return None

    def _is_stored_here(self, *, key: WorkflowSessionKeyDAO) -> bool:
        """Return whether ``key`` names a listed sidebar of exactly this primary."""
        return (
            key.is_sidebar
            and key.orchestrator_session_id == self._session.session_id
            and key.session_id in self._stored
        )

    def sidebar_view_for(self, *, key: WorkflowSessionKeyDAO) -> Optional[SidebarViewDAO]:
        """Return the mode and subject the modal paints before any read completes."""
        mode: Optional[SidebarMode] = self.sidebar_mode_for(key=key)
        facts: Optional[SidebarSessionDAO] = self._facts_for(key=key)
        if mode is None or facts is None:
            return None
        return SidebarViewDAO(
            mode=mode,
            sidebar_subject=facts.sidebar_subject,
            history_reader=partial(
                self._read_transcript,
                key=key,
                finished_before=datetime.now(timezone.utc) if mode == "live" else None,
            ),
        )

    async def _read_transcript(
        self, *, key: WorkflowSessionKeyDAO, finished_before: Optional[datetime]
    ) -> list[TranscriptEntryDAO]:
        """Read the stored entries of a sidebar; the pane shows them before any live event.

        Args:
            key (WorkflowSessionKeyDAO): Sidebar whose stored log is read.
            finished_before (Optional[datetime]): When a live view was opened. Only turns that
                had ended by then come from the log: every later turn reaches the view as live
                events, even when it ends before this read runs. ``None`` reads every turn.

        Returns:
            list[TranscriptEntryDAO]: Completed entries in order; empty when nothing is stored.
        """
        store: Optional[SessionHistoryStoreProtocol] = self._session.history_store
        if store is None or not await store.session_exists(session_id=key.session_id):
            return []
        events: list[SessionHistoryEventDAO] = await store.load_events(session_id=key.session_id)
        return await asyncio.to_thread(self._build_entries, events=events, finished_before=finished_before)

    @staticmethod
    def _build_entries(
        *, events: list[SessionHistoryEventDAO], finished_before: Optional[datetime]
    ) -> list[TranscriptEntryDAO]:
        """Project the events, leaving out turns that had not ended by ``finished_before``."""
        if finished_before is None:
            return ReplayEntryProjector.build_entries(events=events)
        finished: set[Optional[str]] = {
            event.turn_id
            for event in events
            if event.kind in TURN_TERMINAL_EVENT_KINDS and event.recorded_at < finished_before
        }
        return ReplayEntryProjector.build_entries(
            events=[event for event in events if event.turn_id is None or event.turn_id in finished]
        )

    def _facts_for(self, *, key: WorkflowSessionKeyDAO) -> Optional[SidebarSessionDAO]:
        """Return the live or stored facts of ``key``, else ``None``."""
        live: Optional[_LiveSidebar] = self._live
        if live is not None and live.key == key:
            return self._stored_facts(sidebar=live)
        if not self._is_stored_here(key=key):
            return None
        return self._stored[key.session_id].sidebar

    def sidebar_rows(self) -> tuple[WorkflowSessionRowDAO, ...]:
        """Return the live row and every stored row of this primary, oldest first."""
        live: Optional[_LiveSidebar] = self._live
        dated: list[tuple[datetime, WorkflowSessionRowDAO]] = [
            (metadata.created_at, self._stored_row(metadata=metadata, facts=metadata.sidebar))
            for session_id, metadata in self._stored.items()
            if metadata.sidebar is not None and (live is None or session_id != live.key.session_id)
        ]
        if live is not None:
            dated.append((live.created_at, self._live_row(sidebar=live)))
        return tuple(
            workflow_row
            for _created, row in sorted(dated, key=lambda item: item[0])
            for workflow_row in (row, *self._workflow_rows_below(row=row))
        )

    def _workflow_rows_below(self, *, row: WorkflowSessionRowDAO) -> tuple[WorkflowSessionRowDAO, ...]:
        """Return the workflow rows that belong directly below one sidebar row."""
        if self._workflow_observation is None:
            return ()
        return self._workflow_observation.rows_for(sidebar_session_id=row.key.session_id)

    def find_workflow_service(self, *, key: WorkflowSessionKeyDAO) -> Optional["DetachedWorkflowAppService"]:
        """Return the service of the sidebar that launched the workflow row ``key``, else ``None``."""
        if self._workflow_observation is None:
            return None
        return self._workflow_observation.find_service(key=key)

    async def refresh_sidebar_workflows(self) -> None:
        """Observe the ended sidebars that own workflows, then re-read every sidebar's workflows."""
        observation: Optional[SidebarWorkflowObservation] = self._workflow_observation
        if observation is None or self._closed:
            return
        live: Optional[_LiveSidebar] = self._live
        ended: tuple[str, ...] = tuple(
            session_id for session_id in self._stored if live is None or session_id != live.key.session_id
        )
        try:
            await observation.observe_ended_sidebars(sidebar_session_ids=ended)
            await observation.refresh()
        except Exception:  # noqa: BLE001 - unreadable workflows only hide their own rows
            log_error(msg="sidebar_workflow_refresh_failed")

    def _live_row(self, *, sidebar: _LiveSidebar) -> WorkflowSessionRowDAO:
        """Return the row of the sidebar this owner runs."""
        return self._row(
            key=sidebar.key,
            status="ending" if sidebar.sealed else "running",
            facts=self._stored_facts(sidebar=sidebar),
        )

    def _stored_row(
        self, *, metadata: SessionHistoryMetadataDAO, facts: SidebarSessionDAO
    ) -> WorkflowSessionRowDAO:
        """Return a stored row; an open record nobody owns is shown as ``interrupted``."""
        key: WorkflowSessionKeyDAO = WorkflowSessionKeyDAO(
            source="sidebar",
            orchestrator_session_id=self._session.session_id,
            session_id=metadata.session_id,
        )
        return self._row(
            key=key, status="interrupted" if facts.status == "open" else facts.status, facts=facts
        )

    @staticmethod
    def _row(*, key: WorkflowSessionKeyDAO, status: str, facts: SidebarSessionDAO) -> WorkflowSessionRowDAO:
        """Build one ``[Sidebar]`` list row."""
        return WorkflowSessionRowDAO(
            key=key,
            role="sidebar",
            status=status,
            task_summary=TaskPreview.build(task_text=f"[Sidebar] {facts.sidebar_subject}"),
            task_text=facts.sidebar_subject,
            task_text_complete=True,
            sidebar=facts,
        )

    async def load_sidebar_progress(self, *, key: WorkflowSessionKeyDAO) -> SessionProgressSnapshotDAO:
        """Return the status and header of a live or stored sidebar, or a removal for any other key."""
        facts: Optional[SidebarSessionDAO] = self._facts_for(key=key)
        loader: Optional["WorkflowVisualizerLoader"] = self._history_loader()
        if facts is None or loader is None:
            return self._removed_snapshot(key=key)
        snapshot: SessionProgressSnapshotDAO = await loader.load_sidebar_progress(
            key=key, sidebar=facts, is_live=self.sidebar_mode_for(key=key) == "live"
        )
        live: Optional[_LiveSidebar] = self._live
        if live is None or live.key != key:
            return self._as_stored(snapshot=snapshot)
        await self._refresh_latest_answer(sidebar=live)
        return self._as_live(snapshot=snapshot, sidebar=live)

    def _history_loader(self) -> Optional["WorkflowVisualizerLoader"]:
        """Return the bounded reader over the primary's history store, built once."""
        store: Optional[SessionHistoryStoreProtocol] = self._session.history_store
        if store is None:
            return None
        if self._loader is None:
            # Lazy: the loader module sits behind the CLI/TUI import cycle.
            from src.tui.workflow_visualizer_loader import (
                HeadlessWorkflowVisualizerConfigDAO,
                WorkflowVisualizerLoader,
            )

            self._loader = WorkflowVisualizerLoader(
                config=HeadlessWorkflowVisualizerConfigDAO(session_reference=self._session.session_id),
                store=store,
            )
        return self._loader

    @staticmethod
    def _as_stored(*, snapshot: SessionProgressSnapshotDAO) -> SessionProgressSnapshotDAO:
        """Show an open record nobody owns as ``interrupted``; terminal statuses pass through."""
        if snapshot.status != "running":
            return snapshot
        return snapshot.model_copy(update={"status": "interrupted"})

    def _as_live(
        self, *, snapshot: SessionProgressSnapshotDAO, sidebar: _LiveSidebar
    ) -> SessionProgressSnapshotDAO:
        """Overlay the owner's live state: pinned model, status, preparing notice and ask permission."""
        pinned = sidebar.model.settings
        preparing: bool = snapshot.availability == "unavailable" and sidebar.phase == "preparing"
        offer: _SendOffer = self._send_offer(sidebar=sidebar)
        serial: int = self._status_serial
        states: str = ",".join(f"{turn}={item.state}" for turn, item in sidebar.approvals.items())
        return snapshot.model_copy(
            update={
                "revision": f"{snapshot.revision}:{sidebar.phase}:{sidebar.sealed}:{offer.action}:{states}",
                "availability": "empty" if preparing else snapshot.availability,
                "notice": SIDEBAR_PREPARING_NOTICE if preparing else snapshot.notice,
                "status": "ending" if sidebar.sealed else "running",
                "final_read_complete": False,
                "header": SessionProgressHeaderDAO.from_evidence(
                    own_session_id=sidebar.key.session_id,
                    model_name=pinned.model_name,
                    parent_session_id=sidebar.key.orchestrator_session_id,
                ),
                "sidebar_phase": sidebar.phase,
                "sidebar_waiting_messages": sidebar.waiting_messages,
                "sidebar_send_action": offer.action,
                "sidebar_send_turn_id": offer.turn_id,
                "sidebar_send_hint": SIDEBAR_UNBOUND_HINT if offer.unbound else offer.hint,
                "sidebar_serial": serial,
            }
        )

    async def load_sidebar_sessions(self) -> None:
        """List this primary's stored sidebars once per mount; a failed read leaves the list as it was."""
        store: Optional[SessionHistoryStoreProtocol] = self._session.history_store
        if store is None or self._stored_listed or self._closed:
            return
        self._stored_listed = True
        try:
            listed: tuple[SessionHistoryMetadataDAO, ...] = await store.list_sidebar_sessions(
                parent_session_id=self._session.session_id
            )
        except Exception:  # noqa: BLE001 - an unreadable history only hides stored rows
            log_error(msg="sidebar_list_failed")
            return
        for metadata in listed:
            self._remember_stored(metadata=metadata)
        self._announce_status()

    def _remember_stored(self, *, metadata: SessionHistoryMetadataDAO) -> None:
        """Keep a listed record of this primary that carries sidebar facts."""
        if metadata.sidebar is None or metadata.parent_session_id != self._session.session_id:
            return
        self._stored[metadata.session_id] = metadata

    @staticmethod
    def _removed_snapshot(*, key: WorkflowSessionKeyDAO) -> SessionProgressSnapshotDAO:
        """Report that ``key`` is no longer this owner's sidebar."""
        return SessionProgressSnapshotDAO(
            key=key,
            revision="",
            source_generation="sidebar:removed",
            availability="unavailable",
            observed_at=datetime.now(timezone.utc).isoformat(),
            task_text="",
            task_text_complete=False,
            status="removed",
            membership_removed=True,
        )

    @staticmethod
    def _stored_facts(*, sidebar: _LiveSidebar) -> SidebarSessionDAO:
        """Return the stored facts of ``sidebar`` as the history record shows them."""
        return SidebarSessionDAO(
            sidebar_subject=sidebar.request.sidebar_subject,
            reasoning_level=sidebar.model.settings.reasoning_level,
        )

    # ---- lifecycle -----------------------------------------------------------

    async def close(self) -> None:
        """Seal the sidebar and join every owned task, even across repeated cancellation."""
        self._closed = True
        sidebar: Optional[_LiveSidebar] = self._live
        if sidebar is not None:
            self._seal_and_schedule_finalizer(sidebar=sidebar)
        cancelled: bool = False
        while self._tasks:
            pending: tuple[asyncio.Task[None], ...] = tuple(self._tasks)
            try:
                await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
            except asyncio.CancelledError:
                cancelled = True
        if self._workflow_observation is not None:
            await self._workflow_observation.close()
        if cancelled:
            raise asyncio.CancelledError

    def _retain(self, *, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run ``coroutine`` as a retained task that ``close`` and the finalizer can join."""
        task: asyncio.Task[None] = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _seal_and_schedule_finalizer(self, *, sidebar: _LiveSidebar) -> None:
        """Seal once (no new asks, no model call afterwards) and schedule the single finalizer."""
        if sidebar.finalizer is not None:
            return
        sidebar.sealed = True
        sidebar.phase = "ending" if sidebar.phase != "failed" else "failed"
        sidebar.finalizer = self._retain(coroutine=self._finalize(sidebar=sidebar))
        self._announce_status()

    # ---- background work -----------------------------------------------------

    async def _run_start(self, *, sidebar: _LiveSidebar) -> None:
        """Build the sidebar session, give it the main session's capabilities, then ask the subject."""
        try:
            if not await self._start_session(sidebar=sidebar):
                return
        except asyncio.CancelledError:
            raise
        except SidebarAdmissionError as error:
            log_error(msg="sidebar_start_refused")
            self._fail_start(sidebar=sidebar, notice=error.notice)
            return
        except (ModelPreparationRequiredError, ValueError) as error:
            log_error(msg="sidebar_prepare_failed")
            self._fail_start(sidebar=sidebar, notice=str(error))
            return
        except Exception:  # noqa: BLE001 - a failed start is reported locally, never to the primary
            log_error(msg="sidebar_start_failed")
            self._fail_start(sidebar=sidebar, notice=SIDEBAR_START_FAILED_NOTICE)
            return
        await self._send(sidebar=sidebar, text=sidebar.request.sidebar_subject, waiting=False)

    async def _start_session(self, *, sidebar: _LiveSidebar) -> bool:
        """Run the start steps in order; return ``False`` when the sidebar was sealed meanwhile."""
        if sidebar.sealed:
            return False
        session: SloAgentSession = await self._session.build_sidebar(
            sidebar_session_id=sidebar.key.session_id,
            sidebar_request=sidebar.request,
            sidebar_model=sidebar.model,
        )
        sidebar.session = session
        sidebar.history_created = True
        if sidebar.sealed:
            return False
        try:
            gateway: ChannelGateway = await self._port.open_sidebar_gateway()
        except SidebarAdmissionError:
            raise
        except Exception:  # noqa: BLE001 - any failure to open the queue is one refusal
            raise SidebarAdmissionError(reason="queue_unavailable") from None
        self._port.attach_sidebar_capabilities(session=session, gateway=gateway)
        if self._workflow_observation is not None:
            self._workflow_observation.observe_live_sidebar(session=session)
        await session.prepare_startup()
        if sidebar.sealed:
            return False
        opening: SidebarOpeningDAO = await self._context().build_opening(
            parent_session_id=sidebar.key.orchestrator_session_id, sidebar_request=sidebar.request
        )
        if opening.availability == "unavailable" and not sidebar.sealed:
            self._port.show_sidebar_notice(message=SIDEBAR_CONTEXT_UNAVAILABLE_NOTICE)
        await session.record_sidebar_opening(opening=opening)
        if sidebar.sealed:
            return False
        sidebar.queue = await SidebarPromptQueue.open(
            gateway=gateway,
            channel_id=self._port.sidebar_channel_id(),
            sidebar_session_id=sidebar.key.session_id,
        )
        if sidebar.sealed:
            return False
        display: SidebarDisplaySink = SidebarDisplaySink(
            key=sidebar.key,
            port=self._port,
            observation=self._workflow_observation,
            operator_participant_id=sidebar.queue.operator_participant_id,
        )
        await session.start_channel_delivery(
            gateway=gateway,
            runner=SidebarTurnRunner(
                session=session,
                presenter=_BoundPresenter(owner=self, sidebar=sidebar),
                observer=display.observe,
            ),
            display=display,
            operator_participant_id=sidebar.queue.operator_participant_id,
            durable_inbox=False,
            reply_to_operator=False,
        )
        return not sidebar.sealed

    def _fail_start(self, *, sidebar: _LiveSidebar, notice: str) -> None:
        """Mark a start that did not finish as failed and tell the operator why."""
        sidebar.startup_failed = True
        sidebar.phase = "failed"
        self._port.show_sidebar_notice(message=notice)
        self._announce_status()

    async def _run_question(
        self,
        *,
        sidebar: _LiveSidebar,
        question: str,
        waiting: bool,
        stop_task: Optional[asyncio.Task[None]],
    ) -> None:
        """Queue one local question; one typed while a turn stops is sent once that turn is over."""
        if stop_task is not None:
            await asyncio.wait({stop_task})
        await self._send(sidebar=sidebar, text=question, waiting=waiting)

    async def _stop_turn(self, *, sidebar: _LiveSidebar, pending_send: Optional[asyncio.Task[None]]) -> None:
        """Abort the turn, give untaken text back, resume the queue and return to ``ready`` once settled."""
        session: Optional[SloAgentSession] = sidebar.session
        queue: Optional[SidebarPromptQueue] = sidebar.queue
        poller: Optional[ChannelPoller] = session.channel_poller if session is not None else None
        run: Optional[asyncio.Task[TurnOutcomeDAO]] = None
        try:
            if session is not None and poller is not None and queue is not None:
                run = self._abort_running_turn(session=session, poller=poller)
                await self._join_pending_send(pending_send=pending_send)
                texts: list[str] = await queue.cancel_untaken(poller=poller)
                if poller.current_run_task not in (None, run):
                    run = self._abort_running_turn(session=session, poller=poller)
                if texts:
                    self._port.restore_sidebar_draft(key=sidebar.key, text="\n\n".join(texts))
                poller.resume()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed stop must still leave the sidebar usable
            log_error(msg="sidebar_stop_failed")
            if poller is not None:
                poller.resume()
        if run is not None:
            await asyncio.wait({run})
        self._return_to_ready(sidebar=sidebar)

    @staticmethod
    def _abort_running_turn(
        *, session: SloAgentSession, poller: ChannelPoller
    ) -> Optional[asyncio.Task[TurnOutcomeDAO]]:
        """Pause the queue, abort the run in flight and arm its hard cancel; return that run."""
        poller.pause(reason="aborted")
        run: Optional[asyncio.Task[TurnOutcomeDAO]] = poller.current_run_task
        session.abort()
        poller.cancel_current_after(grace_seconds=SIDEBAR_ABORT_GRACE_SECONDS)
        return run

    @staticmethod
    async def _join_pending_send(*, pending_send: Optional[asyncio.Task[None]]) -> None:
        """Let the messages typed before the stop finish reaching the queue, so stopping can take them back."""
        if pending_send is None or pending_send.done():
            return
        await asyncio.wait({pending_send}, timeout=SIDEBAR_ABORT_GRACE_SECONDS)

    def _return_to_ready(self, *, sidebar: _LiveSidebar) -> None:
        """Leave ``stopping``: ``ready``, or still busy when a message typed meanwhile runs next."""
        if sidebar.sealed or sidebar.phase != "stopping":
            return
        sidebar.phase = "answering" if sidebar.waiting_messages > 0 else "ready"
        self._announce_status()

    async def _send(self, *, sidebar: _LiveSidebar, text: str, waiting: bool) -> None:
        """Send one prompt to the sidebar's own queue, in typing order; the poller runs it."""
        queue: Optional[SidebarPromptQueue] = sidebar.queue
        if queue is None or sidebar.sealed:
            return
        try:
            async with sidebar.send_order:
                await queue.send(text=text)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one unsent question never ends the sidebar
            log_error(msg="sidebar_prompt_send_failed")
            self._forget_unsent(sidebar=sidebar, waiting=waiting)
            self._port.restore_sidebar_draft(key=sidebar.key, text=text)
            self._port.show_sidebar_notice(message=SIDEBAR_DELIVERY_NOTICES["queue_unavailable"])
            self._announce_status()

    @staticmethod
    def _forget_unsent(*, sidebar: _LiveSidebar, waiting: bool) -> None:
        """Stop counting a message that never reached the queue; with nothing left to run, be ready."""
        if sidebar.sealed or sidebar.phase != "answering":
            return
        if waiting:
            sidebar.waiting_messages = max(0, sidebar.waiting_messages - 1)
        else:
            sidebar.prompt_starting = False
        if not sidebar.turn_begun and not sidebar.prompt_starting and sidebar.waiting_messages == 0:
            sidebar.phase = "ready"

    # ---- turn presentation (called by the sidebar's turn runner) -------------

    async def _begin_turn(self, *, sidebar: _LiveSidebar, text: str) -> None:
        """A turn started, typed by the operator or not: the sidebar is answering."""
        if sidebar.sealed:
            return
        sidebar.turn_begun = True
        if sidebar.phase != "stopping":
            sidebar.phase = "answering"
            self._count_started_prompt(sidebar=sidebar)
        self._announce_status()
        await self._port.begin_sidebar_turn(key=sidebar.key, text=text)

    @staticmethod
    def _count_started_prompt(*, sidebar: _LiveSidebar) -> None:
        """Stop counting the prompt that just started; one asked while idle was never counted as waiting."""
        if sidebar.prompt_starting:
            sidebar.prompt_starting = False
            return
        sidebar.waiting_messages = max(0, sidebar.waiting_messages - 1)

    @staticmethod
    def _is_operator_steering(*, event: AgentStreamEventDAO) -> bool:
        """Return whether the agent just took a message the operator typed, not a workflow's report or note."""
        return (
            event.kind == "steering_applied"
            and event.sub_agent_id is None
            and event.delivery_kind == "forced_prompt"
            and event.sender_name == OPERATOR_SENDER_LABEL
        )

    async def _present_event(self, *, sidebar: _LiveSidebar, event: AgentStreamEventDAO) -> None:
        """Paint one live event; nothing is shown once the sidebar is sealed."""
        if sidebar.sealed:
            return
        if sidebar.phase == "answering" and self._is_operator_steering(event=event):
            sidebar.waiting_messages = max(0, sidebar.waiting_messages - 1)
            self._announce_status()
        await self._port.present_sidebar_event(key=sidebar.key, event=event)

    async def _end_turn(
        self, *, sidebar: _LiveSidebar, outcome: TurnOutcomeDAO, failure_already_shown: bool
    ) -> None:
        """A turn ended: the sidebar is ready again and the view closes the turn."""
        was_begun: bool = sidebar.turn_begun
        sidebar.turn_begun = False
        # A message still waiting becomes the next turn's prompt at once: stay busy, so the keys
        # and hints never offer "end sidebar" in the gap between the two turns.
        next_turn_queued: bool = sidebar.waiting_messages > 0
        if not sidebar.sealed and sidebar.phase == "answering" and not next_turn_queued:
            sidebar.phase = "ready"
        self._announce_status()
        if was_begun and not sidebar.sealed:
            await self._port.end_sidebar_turn(
                key=sidebar.key, outcome=outcome, failure_already_shown=failure_already_shown
            )

    def _announce_status(self) -> None:
        """Tell the view the sidebar's status changed; a later snapshot carries a higher serial."""
        self._status_serial += 1
        live: Optional[_LiveSidebar] = self._live
        if live is not None:
            self._port.push_sidebar_state(
                key=live.key,
                phase=live.phase,
                waiting_messages=live.waiting_messages,
                serial=self._status_serial,
            )
        self._port.request_sidebar_refresh()

    def _context(self) -> SidebarContext:
        """Return the fork builder bound to the primary's history store."""
        store: Optional[SessionHistoryStoreProtocol] = self._session.history_store
        if store is None:
            raise RuntimeError("Sidebar needs session history.")
        return SidebarContext(history_store=store)

    async def _finalize(self, *, sidebar: _LiveSidebar) -> None:
        """End a sealed sidebar in order; a failing step is logged and the next still runs."""
        try:
            await self._guarded(step=self._join_sends(sidebar=sidebar), name="join_sends")
            await self._guarded(step=self._settle_work(sidebar=sidebar), name="settle_work")
            await self._guarded(step=self._stop_delivery(sidebar=sidebar), name="stop_delivery")
            await self._guarded(step=self._close_queue(sidebar=sidebar), name="close_queue")
            await self._guarded(step=self._close_session(sidebar=sidebar), name="close_session")
            await self._guarded(step=self._store_terminal_status(sidebar=sidebar), name="store_status")
        finally:
            if self._live is sidebar:
                self._live = None
            self._announce_status()
        # Counting reads and may wait for handle files, so it never holds up the end itself.
        await self._guarded(step=self._announce_running_workflows(sidebar=sidebar), name="workflow_notice")

    @staticmethod
    async def _guarded(*, step: Coroutine[Any, Any, None], name: str) -> None:
        """Run one end step; log its failure instead of raising."""
        try:
            await step
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one failed step must not skip the next
            log_error(msg=f"sidebar_end_step_failed step={name}")

    async def _join_sends(self, *, sidebar: _LiveSidebar) -> None:
        """Wait for every admitted send to settle; a committed row stays in the queue."""
        sends: list[asyncio.Task[None]] = [
            approval.task for approval in sidebar.approvals.values() if approval.task is not None
        ]
        await asyncio.gather(*sends, return_exceptions=True)

    async def _settle_work(self, *, sidebar: _LiveSidebar) -> None:
        """Abort the run and arm its hard cancel, then give the start task a grace period."""
        stop_task: Optional[asyncio.Task[None]] = sidebar.stop_task
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
        self._abort_run(sidebar=sidebar)
        work: Optional[asyncio.Task[None]] = sidebar.work
        if work is None or work.done():
            return
        await asyncio.wait({work}, timeout=SIDEBAR_ABORT_GRACE_SECONDS)
        if not work.done():
            work.cancel()
        await asyncio.gather(work, return_exceptions=True)

    @staticmethod
    def _abort_run(*, sidebar: _LiveSidebar) -> None:
        """Start no further queued prompt, abort the running one and arm its hard cancel."""
        session: Optional[SloAgentSession] = sidebar.session
        if session is None:
            return
        poller = session.channel_poller
        if poller is not None:
            poller.pause(reason="sidebar_closed")
            poller.cancel_current_after(grace_seconds=SIDEBAR_ABORT_GRACE_SECONDS)
        session.abort()

    async def _stop_delivery(self, *, sidebar: _LiveSidebar) -> None:
        """Stop the sidebar's poller; a run that slipped in during the settling is aborted too."""
        session: Optional[SloAgentSession] = sidebar.session
        if session is None or session.channel_poller is None:
            return
        self._abort_run(sidebar=sidebar)
        await session.stop_channel_delivery(reason="sidebar_closed")

    async def _close_queue(self, *, sidebar: _LiveSidebar) -> None:
        """Close the operator's side of the sidebar's queue."""
        if sidebar.queue is not None:
            await sidebar.queue.close()

    async def _close_session(self, *, sidebar: _LiveSidebar) -> None:
        """Release the sidebar session's model, connectors and sub-agents."""
        if sidebar.session is not None:
            await sidebar.session.dispose_unmounted_session()

    async def _announce_running_workflows(self, *, sidebar: _LiveSidebar) -> None:
        """Tell the operator how many of the sidebar's workflows keep running; none is signalled."""
        observation: Optional[SidebarWorkflowObservation] = self._workflow_observation
        if observation is None or self._closed:
            return
        running: int = await observation.live_workflow_count(sidebar_session_id=sidebar.key.session_id)
        if running == 0:
            return
        self._port.show_sidebar_notice(message=_running_workflows_notice(count=running))

    async def _store_terminal_status(self, *, sidebar: _LiveSidebar) -> None:
        """Store ``completed`` or ``failed``; a storage failure leaves the sidebar sealed with a notice."""
        store: Optional[SessionHistoryStoreProtocol] = self._session.history_store
        if store is None or not sidebar.history_created:
            return
        status: Literal["completed", "failed"] = "failed" if sidebar.startup_failed else "completed"
        try:
            stored: SessionHistoryMetadataDAO = await store.finalize_sidebar_session(
                session_id=sidebar.key.session_id,
                parent_session_id=sidebar.key.orchestrator_session_id,
                status=status,
            )
        except Exception:  # noqa: BLE001 - never report completed when the store refused it
            log_error(msg="sidebar_finalize_failed")
            self._port.show_sidebar_notice(message=SIDEBAR_FINALIZE_FAILED_NOTICE)
            await self._remember_open_record(store=store, sidebar=sidebar)
            return
        self._remember_stored(metadata=stored)

    async def _remember_open_record(
        self, *, store: SessionHistoryStoreProtocol, sidebar: _LiveSidebar
    ) -> None:
        """List a sidebar whose terminal status was refused as the open record it still is."""
        try:
            self._remember_stored(metadata=await store.read_metadata(session_id=sidebar.key.session_id))
        except Exception:  # noqa: BLE001 - an unreadable record simply stays unlisted
            log_error(msg="sidebar_reread_failed")

    # ---- send one approved answer to the parent (118.a.3) ---------------------

    def request_sidebar_send(
        self, *, key: WorkflowSessionKeyDAO, turn_id: str, action: Literal["send", "retry"]
    ) -> None:
        """Approve one answer: freeze its envelope, reserve it and schedule the delivery; never awaits.

        Args:
            key (WorkflowSessionKeyDAO): Sidebar whose button was pressed.
            turn_id (str): Turn the pressed button was bound to.
            action (Literal["send", "retry"]): The action the pressed button offered.

        Raises:
            SidebarDeliveryError: ``not_eligible``, ``binding_unavailable`` or ``invalid_payload``;
                nothing is reserved or sent.
        """
        sidebar: Optional[_LiveSidebar] = self._live
        if sidebar is None or sidebar.key != key or self._closed or sidebar.phase != "ready":
            raise SidebarDeliveryError(reason="not_eligible")
        if sidebar.channel is None or self._port.sidebar_delivery_channel() is not sidebar.channel:
            raise SidebarDeliveryError(reason="binding_unavailable")
        offer: _SendOffer = self._send_offer(sidebar=sidebar)
        if (offer.action, offer.turn_id) != (action, turn_id) or sidebar.latest_answer is None:
            raise SidebarDeliveryError(reason="not_eligible")
        approval: _Approval = sidebar.approvals.get(turn_id) or self._freeze(
            sidebar=sidebar, channel=sidebar.channel, answer=sidebar.latest_answer
        )
        approval.state = "sending"
        sidebar.approvals[turn_id] = approval
        approval.task = self._retain(coroutine=self._deliver(sidebar=sidebar, approval=approval))
        self._announce_status()

    def _freeze(
        self, *, sidebar: _LiveSidebar, channel: SidebarDeliveryChannel, answer: SidebarAnswerDAO
    ) -> _Approval:
        """Fix the envelope of one approval: deterministic id, attribution line and send time."""
        parent_id: str = sidebar.key.orchestrator_session_id
        sidebar_id: str = sidebar.key.session_id
        message_id: UUID = uuid5(NAMESPACE_URL, f"slo/sidebar/{parent_id}/{sidebar_id}/{answer.turn_id}")
        new: NewMessageDAO = channel.build_sidebar_prompt(
            parent_session_id=parent_id,
            message_id=message_id,
            text=self._attributed(sidebar=sidebar, answer=answer),
        )
        return _Approval(answer=answer, new=new)

    @staticmethod
    def _attributed(*, sidebar: _LiveSidebar, answer: SidebarAnswerDAO) -> str:
        """Return the only text that crosses to the parent: attribution line, blank line, exact answer."""
        return f"[From sidebar {sidebar.key.session_id}, sent on your behalf]\n\n{answer.text}"

    def _send_offer(self, *, sidebar: _LiveSidebar) -> _SendOffer:
        """Decide what the modal offers now for the latest completed answer."""
        if sidebar.sealed or self._closed:
            return _SendOffer()
        if sidebar.channel is None:
            return _SendOffer(unbound=True)
        answer: Optional[SidebarAnswerDAO] = sidebar.latest_answer
        if (
            answer is None
            or sidebar.phase != "ready"
            or self._has_other_unresolved(sidebar=sidebar, answer=answer)
        ):
            return _SendOffer()
        approval: Optional[_Approval] = sidebar.approvals.get(answer.turn_id)
        if approval is None:
            return self._first_offer(sidebar=sidebar, answer=answer)
        if approval.state == "unconfirmed" and self._is_retryable(approval=approval):
            return _SendOffer(action="retry", turn_id=answer.turn_id)
        return _SendOffer()

    def _first_offer(self, *, sidebar: _LiveSidebar, answer: SidebarAnswerDAO) -> _SendOffer:
        """Offer Send only for a nonblank answer whose attributed message fits the queue."""
        fits: bool = len(self._attributed(sidebar=sidebar, answer=answer)) <= SIDEBAR_SEND_MAX_CHARACTERS
        if not answer.text.strip() or not fits:
            return _SendOffer()
        if UnexecutedToolCalls.count(answer_text=answer.text) > 0:
            return _SendOffer(hint=SIDEBAR_UNEXECUTED_TOOL_CALLS_HINT)
        return _SendOffer(action="send", turn_id=answer.turn_id)

    @staticmethod
    def _has_other_unresolved(*, sidebar: _LiveSidebar, answer: SidebarAnswerDAO) -> bool:
        """Return whether an approval for another turn is still in flight or awaiting retry."""
        return any(
            approval.is_unresolved() and approval.answer.turn_id != answer.turn_id
            for approval in sidebar.approvals.values()
        )

    @staticmethod
    def _is_retryable(*, approval: _Approval) -> bool:
        """Return whether the queue still retains a row of this envelope (30 days from ``sent_at``)."""
        return datetime.now(timezone.utc) - approval.new.sent_at < SIDEBAR_SEND_RETENTION

    async def _deliver(self, *, sidebar: _LiveSidebar, approval: _Approval) -> None:
        """Read the answer back, queue the frozen envelope once, and settle what the queue reports."""
        channel: Optional[SidebarDeliveryChannel] = sidebar.channel
        try:
            if channel is None or not await self._is_answer_unchanged(sidebar=sidebar, approval=approval):
                raise SidebarDeliveryError(reason="not_eligible")
            stored: ChannelMessageDAO = await channel.send_sidebar_prompt(new=approval.new)
            self._settle(approval=approval, stored=stored)
        except asyncio.CancelledError:
            raise
        except SidebarDeliveryError as error:
            self._settle_refusal(sidebar=sidebar, approval=approval, error=error)
        except Exception as error:  # noqa: BLE001 - an unknown send outcome is resolved by lookup
            log_error(msg="sidebar_send_failed")
            notice: str = self._admission_notice(error=error)
            await self._settle_uncertain(approval=approval, channel=channel, notice=notice)
        finally:
            self._announce_status()

    async def _is_answer_unchanged(self, *, sidebar: _LiveSidebar, approval: _Approval) -> bool:
        """Return whether the stored sidebar history still ends in exactly the approved answer."""
        stored: Optional[SidebarAnswerDAO] = await self._read_answer(session_id=sidebar.key.session_id)
        return stored == approval.answer

    def _settle(self, *, approval: _Approval, stored: ChannelMessageDAO) -> None:
        """Record what the queue row says and show it."""
        if stored.cancelled_at is not None:
            approval.state = "cancelled"
        else:
            approval.state = "accepted" if stored.accepted_at is not None else "queued"
        self._port.show_sidebar_notice(message=_SEND_NOTICES[approval.state])

    def _settle_refusal(
        self, *, sidebar: _LiveSidebar, approval: _Approval, error: SidebarDeliveryError
    ) -> None:
        """Show a refusal; an answer that is no longer sendable releases its reservation."""
        self._port.show_sidebar_notice(message=error.notice)
        if error.reason == "not_eligible":
            sidebar.approvals.pop(approval.answer.turn_id, None)
            return
        approval.state = "refused"

    @staticmethod
    def _admission_notice(*, error: Exception) -> str:
        """Return the notice for a queue refusal (closed or unknown parent) or an unavailable queue."""
        if isinstance(error, (RecipientClosedError, UnknownParticipantError)):
            return SIDEBAR_DELIVERY_NOTICES["admission_refused"]
        return SIDEBAR_DELIVERY_NOTICES["queue_unavailable"]

    async def _settle_uncertain(
        self, *, approval: _Approval, channel: Optional[SidebarDeliveryChannel], notice: str
    ) -> None:
        """Look the row up before deciding; only a missing or unreadable row enables a retry."""
        try:
            found: Optional[ChannelMessageDAO] = (
                None if channel is None else await channel.find_sidebar_prompt(new=approval.new)
            )
        except SidebarDeliveryError as conflict:
            approval.state = "refused"
            self._port.show_sidebar_notice(message=conflict.notice)
            return
        except Exception:  # noqa: BLE001 - an unreadable queue leaves the approval retryable
            log_error(msg="sidebar_send_lookup_failed")
            found = None
        if found is not None:
            self._settle(approval=approval, stored=found)
            return
        approval.state = "unconfirmed"
        self._port.show_sidebar_notice(message=notice)

    async def _refresh_latest_answer(self, *, sidebar: _LiveSidebar) -> None:
        """Re-read the answer of the latest completed turn; only a ready, unsealed sidebar has one."""
        if sidebar.sealed or sidebar.phase != "ready":
            sidebar.latest_answer = None
            return
        sidebar.latest_answer = await self._read_answer(session_id=sidebar.key.session_id)

    async def _read_answer(self, *, session_id: str) -> Optional[SidebarAnswerDAO]:
        """Read the final text of the sidebar's latest turn when that turn completed; else ``None``."""
        store: Optional[SessionHistoryStoreProtocol] = self._session.history_store
        if store is None:
            return None
        try:
            window: HistoryObservationWindowDAO = await store.load_observation_window(session_id=session_id)
        except Exception:  # noqa: BLE001 - an unreadable history offers nothing to send
            log_error(msg="sidebar_answer_read_failed")
            return None
        if window.availability == "unavailable":
            return None
        return self._answer_of_latest_turn(events=list(window.events))

    @staticmethod
    def _answer_of_latest_turn(*, events: list[SessionHistoryEventDAO]) -> Optional[SidebarAnswerDAO]:
        """Return the last tool-less assistant text of the latest turn, if that turn completed.

        The latest turn is the one that last started or ended. Its question is not required: a
        retry after compaction stores none, and a long turn's may lie before the read window.
        """
        latest: Optional[SessionHistoryEventDAO] = next(
            (
                event
                for event in reversed(events)
                if event.kind == "run_started" or event.kind in TURN_TERMINAL_EVENT_KINDS
            ),
            None,
        )
        if latest is None or latest.kind != "run_completed" or latest.turn_id is None:
            return None
        text: Optional[str] = next(
            (
                event.payload.content
                for event in reversed(events)
                if event.turn_id == latest.turn_id
                and event.kind == "assistant_message"
                and event.payload.content is not None
                and not event.payload.tool_calls
            ),
            None,
        )
        return None if text is None else SidebarAnswerDAO(turn_id=latest.turn_id, text=text)
