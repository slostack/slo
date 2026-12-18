"""SidebarPromptQueue — sends the operator's text to the sidebar's own queue row by row (spec 120.a.3)."""

from __future__ import annotations

from uuid import UUID

from config.logger import log_error
from src.agents.slo_agent.channel_delivery.poller import ChannelPoller, channel_participant_id_for_session
from src.channels.dao import ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway

__all__ = ["SidebarPromptQueue"]


class SidebarPromptQueue:
    """The operator's side of one sidebar's queue: a user participant that sends prompts."""

    def __init__(
        self,
        *,
        gateway: ChannelGateway,
        channel_id: UUID,
        sidebar_session_id: str,
        operator: ParticipantDAO,
    ) -> None:
        """Bind the queue to its gateway, channel and registered operator participant.

        Args:
            gateway (ChannelGateway): The open shared gateway.
            channel_id (UUID): The app's TUI channel the prompts travel through.
            sidebar_session_id (str): Canonical UUID of the sidebar session that receives them.
            operator (ParticipantDAO): The operator's user participant for this sidebar.
        """
        self._gateway: ChannelGateway = gateway
        self._channel_id: UUID = channel_id
        self._recipient_id: UUID = channel_participant_id_for_session(session_id=sidebar_session_id)
        self._operator: ParticipantDAO = operator

    @classmethod
    async def open(
        cls, *, gateway: ChannelGateway, channel_id: UUID, sidebar_session_id: str
    ) -> "SidebarPromptQueue":
        """Register the operator participant of one sidebar and return its queue.

        Args:
            gateway (ChannelGateway): The open shared gateway.
            channel_id (UUID): The app's TUI channel.
            sidebar_session_id (str): Canonical UUID of the sidebar session.

        Returns:
            SidebarPromptQueue: A queue ready to send.
        """
        operator: ParticipantDAO = await gateway.register_user(
            channel_id=channel_id,
            name=f"sidebar {sidebar_session_id[:8]} (operator)",
            external_ref=f"operator:{sidebar_session_id}",
        )
        return cls(
            gateway=gateway, channel_id=channel_id, sidebar_session_id=sidebar_session_id, operator=operator
        )

    @property
    def operator_participant_id(self) -> UUID:
        """Return the id the poller treats as the operator, whose prompts get no reply row."""
        return self._operator.id

    async def send(self, *, text: str) -> ChannelMessageDAO:
        """Queue one forced prompt: it joins a running turn at the next safe point, or starts one.

        Args:
            text (str): The prompt text.

        Returns:
            ChannelMessageDAO: The stored row.
        """
        return await self._gateway.send(
            new=NewMessageDAO(
                sender_id=self._operator.id,
                recipient_id=self._recipient_id,
                message_contents=text,
                channel_id=self._channel_id,
                force=True,
            )
        )

    async def cancel_untaken(self, *, poller: ChannelPoller) -> list[str]:
        """Cancel the operator's rows the agent has not taken, oldest first, and return their text.

        Rows from other senders, such as workflow reports, stay queued. A row the agent already
        took is not cancelled and so is not returned.

        Args:
            poller (ChannelPoller): The sidebar session's poller, which owns the queue's admission.

        Returns:
            list[str]: The exact text of each cancelled row, oldest first.
        """
        own_rows: list[ChannelMessageDAO] = sorted(
            (row for row in await poller.pending_prompts() if row.sender_id == self._operator.id),
            key=lambda row: row.message_index,
        )
        cancelled: list[str] = []
        for row in own_rows:
            try:
                if await poller.cancel_queued(message_id=row.id):
                    cancelled.append(row.message_contents)
            except Exception:  # noqa: BLE001 - the texts cancelled so far must still reach the operator
                log_error(msg="sidebar_prompt_cancel_failed")
        return cancelled

    async def close(self) -> None:
        """Close the operator participant; stored rows stay for the queue to settle."""
        await self._gateway.close_user(participant_id=self._operator.id)
