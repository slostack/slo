"""SidebarDisplaySink — shows a sidebar's workflow notes in the sidebar, never in the parent's transcript."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Protocol
from uuid import UUID

from src.channels.dao import ChannelMessageDAO
from src.tui.channel.adapter import NOTE_DISPLAY_PREFIX
from src.tui.workflows.dao import WorkflowSessionKeyDAO

if TYPE_CHECKING:
    from src.tui.sidebar.workflow_observation import SidebarWorkflowObservation

__all__ = ["SidebarNotePort", "SidebarDisplaySink"]


class SidebarNotePort(Protocol):
    """The slice of the view port the sink writes to."""

    async def present_sidebar_note(self, *, key: WorkflowSessionKeyDAO, text: str) -> None:
        """Write one note line into the view of ``key``, if one is open."""
        ...

    def request_sidebar_refresh(self) -> None:
        """Ask for one coalesced refresh of the list and the open view."""
        ...


class SidebarDisplaySink:
    """The sidebar's counterpart of the main session's display sink.

    A note or notice arriving for the sidebar is written into the sidebar's pane and the sidebar's
    workflow state is brought up to date. A report that is about to run as a turn gets the same
    state update first, so the model reads the truth.
    """

    def __init__(
        self,
        *,
        key: WorkflowSessionKeyDAO,
        port: SidebarNotePort,
        observation: Optional["SidebarWorkflowObservation"],
        operator_participant_id: UUID,
    ) -> None:
        """Bind the sink to one live sidebar.

        Args:
            key (WorkflowSessionKeyDAO): The sidebar the notes belong to.
            port (SidebarNotePort): Where the note line is written.
            observation (Optional[SidebarWorkflowObservation]): Reconciles the sidebar's workflows.
            operator_participant_id (UUID): Sender of the operator's own prompts, which need no reconcile.
        """
        self._key: WorkflowSessionKeyDAO = key
        self._port: SidebarNotePort = port
        self._observation: Optional["SidebarWorkflowObservation"] = observation
        self._operator_participant_id: UUID = operator_participant_id
        self._shown_ids: set[UUID] = set()

    async def show(self, *, message: ChannelMessageDAO) -> None:
        """Write the note line once per row, then reconcile the sidebar's workflows."""
        if message.id not in self._shown_ids:
            await self._port.present_sidebar_note(
                key=self._key,
                text=f"{NOTE_DISPLAY_PREFIX} {message.sender_name}: {message.message_contents}",
            )
            self._shown_ids.add(message.id)
        await self.observe(message=message)

    async def observe(self, *, message: ChannelMessageDAO) -> None:
        """Reconcile the sidebar's workflows for a row the operator did not send."""
        if self._observation is None or message.sender_id == self._operator_participant_id:
            return
        await self._observation.reconcile(sidebar_session_id=self._key.session_id)
        self._port.request_sidebar_refresh()
