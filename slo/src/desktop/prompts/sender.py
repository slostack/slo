"""DesktopPromptSender: the one owner of desktop prompt admission, receipts and reply acceptance (113.a.2.2 §5, §6.2).

The desktop never runs a prompt. This sender only queues the prompt row; the session's
ChannelPoller runs it and writes the reply, and the desktop reads the answer from history.
"""

from __future__ import annotations

from typing import Optional
from uuid import UUID

from pydantic import ValidationError

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.channels.dao import ChannelDAO, ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.errors import RecipientClosedError, UnknownParticipantError
from src.channels.gateway import ChannelGateway
from src.desktop.prompts.dao import MAX_PROMPT_CHARS, PromptReceiptDAO, PromptTextDAO
from src.desktop.protocol import DesktopRequestError
from src.desktop.sessions.dao import LocalSessionSummaryDAO
from src.desktop.sessions.finder import LiveSessionFinder

__all__ = ["DesktopPromptSender"]


class DesktopPromptSender:
    """Admits the desktop's prompts into the channel queue and reports what became of each.

    WHAT: Owns the desktop identity (one channel and one user per machine and OS user), the
        idempotent admission of a prompt, the receipt of each prompt, and acceptance of the
        replies addressed to the desktop user.
    WHO: The desktop helper routes send_prompt, get_prompt_receipt and the reply sweep here.
    WHEN: Built once when the helper starts (create) and closed when the helper stops (close).
        The channel row and the user row outlive the helper; pending prompts survive close.
    """

    def __init__(
        self,
        *,
        gateway: ChannelGateway,
        finder: LiveSessionFinder,
        desktop_channel: ChannelDAO,
        desktop_user: ParticipantDAO,
    ) -> None:
        """Bind the sender to the queue, the liveness authority and this machine's desktop identity.

        Args:
            gateway (ChannelGateway): Open queue gateway.
            finder (LiveSessionFinder): Decides whether a session is live before a send.
            desktop_channel (ChannelDAO): The registered desktop channel of this machine.
            desktop_user (ParticipantDAO): The registered desktop user of this OS login.
        """
        self._gateway: ChannelGateway = gateway
        self._finder: LiveSessionFinder = finder
        self._desktop_channel: ChannelDAO = desktop_channel
        self._desktop_user: ParticipantDAO = desktop_user

    @classmethod
    async def create(
        cls,
        *,
        gateway: ChannelGateway,
        finder: LiveSessionFinder,
        host_name: str,
        os_user: str,
    ) -> "DesktopPromptSender":
        """Register this machine's desktop channel and this OS login's desktop user, then build the sender.

        WHAT: Registers the channel under its stable id, so every helper on this machine shares it,
            and registers the user by its OS login, so a restarted helper keeps the same identity.
        WHO: run_default_helper (src/cli/desktop_commands.py), once per helper start.
        WHEN: Before the helper serves its first request.

        Args:
            gateway (ChannelGateway): Open queue gateway.
            finder (LiveSessionFinder): Liveness authority for sends.
            host_name (str): Name of this machine, as ``socket.gethostname()`` reports it.
            os_user (str): Login of the OS user running the helper, as ``getpass.getuser()`` reports it.

        Returns:
            DesktopPromptSender: The sender with its identity registered.
        """
        channel_name: str = f"desktop@{host_name}"
        desktop_channel: ChannelDAO = await gateway.register_channel(
            kind="desktop",
            name=channel_name,
            channel_id=ChannelGateway.stable_channel_id(kind="desktop", name=channel_name),
        )
        desktop_user: ParticipantDAO = await gateway.register_user(
            channel_id=desktop_channel.id,
            name=f"{os_user} (desktop)",
            external_ref=os_user,
        )
        return cls(
            gateway=gateway,
            finder=finder,
            desktop_channel=desktop_channel,
            desktop_user=desktop_user,
        )

    async def send_prompt(self, *, session_id: str, client_message_id: UUID, text: str) -> PromptReceiptDAO:
        """Queue one prompt for a live session, once per client_message_id, and return its receipt.

        WHAT: Checks the text, then the row already stored under the id, then session liveness,
            then queues the row. Idempotency comes before liveness, so a retry after the session
            stopped still returns the original receipt. A row that a concurrent send stored first
            goes through the same match check as one found before queuing.
        WHO: The helper's send_prompt route, once per renderer send and once per retry.
        WHEN: Any time the helper runs. The queued row waits until the session's poller runs it.

        Args:
            session_id (str): Recipient session id.
            client_message_id (UUID): Renderer id of the prompt; becomes the channel row id.
            text (str): Prompt text; trimmed and bounded to MAX_PROMPT_CHARS.

        Returns:
            PromptReceiptDAO: The receipt of the stored prompt.

        Raises:
            DesktopRequestError: ``invalid_prompt`` for empty or over-long text;
                ``idempotency_conflict`` when the id holds a different prompt;
                ``session_unavailable`` when the session is not live or stopped accepting prompts.
        """
        prompt_text: str = _validated_prompt_text(text=text)
        recipient_id: UUID = channel_participant_id_for_session(session_id=session_id)
        existing_row: Optional[ChannelMessageDAO] = await self._gateway.find_message(
            message_id=client_message_id
        )
        if existing_row is not None:
            self._ensure_same_prompt(
                channel_message=existing_row, recipient_id=recipient_id, text=prompt_text
            )
            return await self._build_receipt(channel_message=existing_row)
        await self._ensure_session_live(session_id=session_id)
        queued_row: ChannelMessageDAO = await self._queue_prompt(
            client_message_id=client_message_id,
            recipient_id=recipient_id,
            text=prompt_text,
        )
        self._ensure_same_prompt(channel_message=queued_row, recipient_id=recipient_id, text=prompt_text)
        return await self._build_receipt(channel_message=queued_row)

    async def get_prompt_receipt(self, *, client_message_id: UUID) -> PromptReceiptDAO:
        """Return the receipt of a prompt this desktop sent.

        WHAT: Reads the row and answers only for rows sent by this desktop user. Any other row,
            including one sent by another channel, looks the same as a missing one.
        WHO: The helper's get_prompt_receipt route; the renderer calls it for unknown bubbles.
        WHEN: Any time after a send, including after the helper restarted.

        Args:
            client_message_id (UUID): Id of a prompt this desktop sent.

        Returns:
            PromptReceiptDAO: The receipt derived from the row's current state.

        Raises:
            DesktopRequestError: ``prompt_not_found`` when no such prompt was sent from this desktop.
        """
        channel_message: Optional[ChannelMessageDAO] = await self._gateway.find_message(
            message_id=client_message_id
        )
        if channel_message is None or channel_message.sender_id != self._desktop_user.id:
            raise DesktopRequestError(
                code="prompt_not_found",
                message="No prompt with that id was sent from this desktop.",
            )
        return await self._build_receipt(channel_message=channel_message)

    async def accept_pending_replies(self) -> int:
        """Accept every pending reply addressed to the desktop user; repeats accept nothing.

        WHAT: Replies are acknowledged, not rendered. The chat already shows the answer from
            history, so accepting only drains the queue of outbound rows.
        WHO: The helper's reply sweep, every REPLY_SWEEP_INTERVAL_SECONDS while the helper serves.
        WHEN: Repeats on every sweep tick; a failed accept is retried on the next tick.

        Returns:
            int: Number of replies this call accepted.
        """
        pending_channel_messages: list[ChannelMessageDAO] = (
            await self._gateway.list_pending_outbound_messages(
                recipient_ids=[self._desktop_user.id],
            )
        )
        accepted_count: int = 0
        for channel_message in pending_channel_messages:
            if await self._gateway.accept(message_id=channel_message.id):
                accepted_count += 1
        return accepted_count

    async def close(self) -> None:
        """Mark the desktop user absent. Pending prompts and replies are kept.

        WHO: The helper, once its serve loop ends (stdin closed) and its reply sweep has stopped.
        WHEN: Before the gateway is closed; the next helper start registers the same user again.
        """
        await self._gateway.close_user(participant_id=self._desktop_user.id)

    async def _ensure_session_live(self, *, session_id: str) -> None:
        """Raise session_unavailable unless the session is live now.

        Args:
            session_id (str): Recipient session id.

        Raises:
            DesktopRequestError: ``session_unavailable`` when the finder reports no live session.
        """
        session_summary: Optional[LocalSessionSummaryDAO] = await self._finder.find_live_session(
            session_id=session_id
        )
        if session_summary is None:
            raise _session_unavailable()

    async def _queue_prompt(
        self,
        *,
        client_message_id: UUID,
        recipient_id: UUID,
        text: str,
    ) -> ChannelMessageDAO:
        """Insert the prompt row; a recipient that closed after the liveness check is unavailable.

        Args:
            client_message_id (UUID): Id of the new row.
            recipient_id (UUID): The session's agent participant id.
            text (str): Trimmed prompt text.

        Returns:
            ChannelMessageDAO: The stored row (the existing one when a concurrent send won the race).

        Raises:
            DesktopRequestError: ``session_unavailable`` when the recipient is closed or unknown.
        """
        try:
            return await self._gateway.send(
                new=NewMessageDAO(
                    id=client_message_id,
                    sender_id=self._desktop_user.id,
                    recipient_id=recipient_id,
                    message_contents=text,
                    message_type="prompt",
                    channel_id=self._desktop_channel.id,
                    force=False,
                )
            )
        except (RecipientClosedError, UnknownParticipantError) as error:
            raise _session_unavailable() from error

    def _ensure_same_prompt(
        self,
        *,
        channel_message: ChannelMessageDAO,
        recipient_id: UUID,
        text: str,
    ) -> None:
        """Raise idempotency_conflict unless the row is this desktop's prompt to this recipient with this text.

        WHAT: Compares the sender, the recipient and the text. The id already matched, because the
            row was found by it.
        WHO: send_prompt, for a row found before queuing and for the row a send gets back after queuing.
        WHEN: Before any receipt is returned for an id that already holds a row.

        Args:
            channel_message (ChannelMessageDAO): The stored row under the client message id.
            recipient_id (UUID): The session's agent participant id the caller asked for.
            text (str): The trimmed text the caller asked for.

        Raises:
            DesktopRequestError: ``idempotency_conflict`` when any of the three differs.
        """
        is_same_prompt: bool = (
            channel_message.sender_id == self._desktop_user.id
            and channel_message.recipient_id == recipient_id
            and channel_message.message_contents == text
        )
        if not is_same_prompt:
            raise DesktopRequestError(
                code="idempotency_conflict",
                message="This prompt id was already used for a different prompt.",
            )

    async def _build_receipt(self, *, channel_message: ChannelMessageDAO) -> PromptReceiptDAO:
        """Look up the prompt's reply and build its receipt.

        WHAT: The reply exists when the row with the stable reply id (ReplyWriter.reply_id_for) is stored.
        WHO: send_prompt and get_prompt_receipt.
        WHEN: On every receipt; the receipt itself is never stored.

        Args:
            channel_message (ChannelMessageDAO): The prompt row.

        Returns:
            PromptReceiptDAO: The receipt for the row's current state.
        """
        reply_id: UUID = ReplyWriter.reply_id_for(request_id=channel_message.id)
        reply: Optional[ChannelMessageDAO] = await self._gateway.find_message(message_id=reply_id)
        return PromptReceiptDAO.from_row(channel_message=channel_message, has_reply=reply is not None)


def _validated_prompt_text(*, text: str) -> str:
    """Trim the prompt and reject text that is empty or longer than MAX_PROMPT_CHARS.

    Args:
        text (str): The text the renderer sent.

    Returns:
        str: The trimmed text, ready to store.

    Raises:
        DesktopRequestError: ``invalid_prompt`` when the trimmed text is empty or too long.
    """
    try:
        return PromptTextDAO(text=text).text
    except ValidationError as error:
        raise DesktopRequestError(
            code="invalid_prompt",
            message=f"A prompt must be 1 to {MAX_PROMPT_CHARS} characters after trimming spaces.",
        ) from error


def _session_unavailable() -> DesktopRequestError:
    """Build the error for a session that cannot take a prompt right now.

    Returns:
        DesktopRequestError: ``session_unavailable`` with a UI-safe message.
    """
    return DesktopRequestError(
        code="session_unavailable",
        message="This session is not running, so it cannot take a prompt.",
    )
