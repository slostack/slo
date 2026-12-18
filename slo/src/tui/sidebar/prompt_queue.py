"""SidebarPromptQueue — sends the operator's text to the sidebar's own queue row by row (spec 120.a.3)."""

from __future__ import annotations

from uuid import UUID

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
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
        """Queue one ordinary (not forced) prompt for the sidebar's agent.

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
                force=False,
            )
        )

    async def close(self) -> None:
        """Close the operator participant; stored rows stay for the queue to settle."""
        await self._gateway.close_user(participant_id=self._operator.id)
