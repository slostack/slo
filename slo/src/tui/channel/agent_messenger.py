"""AgentMessenger — message one agent as one user and read back what happened.

The message box (``AgentComposerComponent``) asks this class; it never sees the
queue. Which user sends is decided by the injected ``MessageSender``: the main
app sends as its session's operator, the workflow visualizer as its own user.
"""

from __future__ import annotations

from typing import Optional, Protocol

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.channels.dao import ChannelMessageDAO, NewMessageDAO, ParticipantDAO, SentMessageRowDAO
from src.channels.gateway import ChannelGateway

__all__ = ["AgentMessenger", "MessageSender"]


class MessageSender(Protocol):
    """Own one registered user; return it only once the queue is open."""

    async def registered_user(self) -> ParticipantDAO:
        """Return the user messages are sent as, opening the queue first when needed.

        Returns:
            ParticipantDAO: The registered user.

        Raises:
            RuntimeError: The sender is not started, or is already closed.
        """
        ...


class AgentMessenger:
    """Message agents as one user and report what happened to each message.

    Every operation asks the sender for its user first, even where the user
    itself is not needed, because that also guarantees an open queue. Errors
    from the sender and the queue pass through unchanged.
    """

    def __init__(self, *, gateway: ChannelGateway, sender: MessageSender) -> None:
        """Bind the messenger to the queue and to the user it sends as.

        Args:
            gateway (ChannelGateway): Queue gateway; the sender opens it.
            sender (MessageSender): Owner of the sending user, asked again on
                every call so a replaced user is followed.
        """
        self._gateway: ChannelGateway = gateway
        self._sender: MessageSender = sender

    async def send_prompt_to_agent(
        self,
        *,
        session_id: str,
        text: str,
        force: bool = False,
    ) -> ChannelMessageDAO:
        """Enqueue one prompt for an agent (108.3).

        The row belongs to the target agent's conversation; its poller or
        runner picks it up. Sending to a closed agent raises.

        Args:
            session_id (str): Target agent session id (canonical or legacy).
            text (str): The prompt text.
            force (bool, optional): True marks the row forced (Ctrl+Enter).
                Defaults to False.

        Returns:
            ChannelMessageDAO: The stored row.

        Raises:
            RecipientClosedError: The target agent is closed.
            UnknownParticipantError: The target agent never joined the queue.
        """
        user: ParticipantDAO = await self._sender.registered_user()
        return await self._gateway.send(
            new=NewMessageDAO(
                sender_id=user.id,
                recipient_id=channel_participant_id_for_session(session_id=session_id),
                message_contents=text,
                channel_id=user.channel_id,
                force=force,
            )
        )

    async def sent_to_agent(self, *, session_id: str, limit: int = 5) -> list[SentMessageRowDAO]:
        """Return the composer rows for what this user sent to one agent.

        Args:
            session_id (str): Target agent session id.
            limit (int, optional): Maximum rows, newest first. Defaults to 5.

        Returns:
            list[SentMessageRowDAO]: Composer rows with derived state and
                reply previews.
        """
        user: ParticipantDAO = await self._sender.registered_user()
        return await self._gateway.sent_rows(
            sender_id=user.id,
            recipient_id=channel_participant_id_for_session(session_id=session_id),
            limit=limit,
        )

    async def notes_to_agent(self, *, session_id: str, limit: int = 5) -> list[ChannelMessageDAO]:
        """Return the newest notes other participants sent to one agent (108.4 C3).

        The workflow modal shows them as soon as they are queued, even while
        the agent is blocked and has not taken them into its context.

        Args:
            session_id (str): Viewed agent session id.
            limit (int, optional): Maximum rows, newest first. Defaults to 5.

        Returns:
            list[ChannelMessageDAO]: Note rows newest first.
        """
        await self._sender.registered_user()
        return await self._gateway.list_recent_notes_to(
            recipient_id=channel_participant_id_for_session(session_id=session_id),
            limit=limit,
        )

    async def agent_participant_status(self, *, session_id: str) -> Optional[str]:
        """Return one agent participant's status, or ``None`` when unknown.

        Args:
            session_id (str): Agent session id to look up.

        Returns:
            Optional[str]: ``open`` or ``closed``, or ``None`` when the
                participant has never registered.
        """
        await self._sender.registered_user()
        participant: Optional[ParticipantDAO] = await self._gateway.find_participant(
            participant_id=channel_participant_id_for_session(session_id=session_id),
        )
        return participant.status if participant is not None else None
