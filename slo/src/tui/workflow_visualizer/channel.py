"""VisualizerChannel — the workflow visualizer's own user on the message queue (124 a.4).

The visualizer never sends as the main app's operator, so opening or closing
its window cannot disturb the main app. Each visualized workflow has one user,
``visualizer:<orchestrator session id>``: opening the visualizer again finds
the same user, and with it the earlier messages and any late reply.
"""

from __future__ import annotations

import asyncio
import getpass
import socket
from collections.abc import Callable
from typing import Optional

from config.logger import log_warning
from src.channels.dao import ChannelDAO, ChannelKind, ChannelMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.tui.channel.outbound_row_poller import OutboundRowPoller

__all__ = ["VisualizerChannel"]

_CHANNEL_KIND: ChannelKind = "tui"


class VisualizerChannel:
    """The visualizer's own user on the queue; implements MessageSender.

    Opened late: a user who only watches creates no queue file. The first
    ``registered_user`` call opens the queue, and callers that arrive meanwhile
    share that one attempt. The channel owns the gateway from then on and
    closes it once, in ``close``.
    """

    def __init__(
        self,
        *,
        gateway: ChannelGateway,
        orchestrator_session_id: str,
        show_notice: Callable[[str], None],
    ) -> None:
        """Bind the channel to one workflow without touching the queue.

        Args:
            gateway (ChannelGateway): Queue gateway, normally not opened yet;
                this channel opens and closes it.
            orchestrator_session_id (str): Workflow whose agents are messaged.
            show_notice (Callable[[str], None]): Shows a notice's text to the user.
        """
        self._gateway: ChannelGateway = gateway
        self._orchestrator_session_id: str = orchestrator_session_id
        self._show_notice: Callable[[str], None] = show_notice
        self._opening: Optional[asyncio.Task[ParticipantDAO]] = None
        self._user: Optional[ParticipantDAO] = None
        self._poller: Optional[OutboundRowPoller] = None
        self._is_closing: bool = False

    async def registered_user(self) -> ParticipantDAO:
        """Return the visualizer's user, opening the queue on the first call.

        The message box replaces, and so cancels, its refresh every 0.5 seconds
        while SQLite may wait 5 seconds for a lock. The attempt is therefore
        shared and shielded: a cancelled caller leaves it running for the next.
        After a failed attempt the next call starts a new one.

        Returns:
            ParticipantDAO: The registered user.

        Raises:
            RuntimeError: The channel is closing or closed.
            OSError: The queue file cannot be created or opened.
            sqlite3.DatabaseError: SQLite cannot open or write the queue.
        """
        if self._is_closing:
            raise RuntimeError("Visualizer channel is closed")
        if self._user is not None:
            return self._user
        if self._opening is None:
            self._opening = asyncio.create_task(self._open_and_register())
            self._opening.add_done_callback(self._forget_opening)
        return await asyncio.shield(self._opening)

    async def _open_and_register(self) -> ParticipantDAO:
        """Open the queue, register the channel and its user, and start receiving.

        Returns:
            ParticipantDAO: The user, new or reopened from an earlier visit.
        """
        await self._gateway.open()
        channel_name: str = f"visualizer@{socket.gethostname()}"
        channel: ChannelDAO = await self._gateway.register_channel(
            kind=_CHANNEL_KIND,
            name=channel_name,
            channel_id=ChannelGateway.stable_channel_id(kind=_CHANNEL_KIND, name=channel_name),
        )
        user: ParticipantDAO = await self._gateway.register_user(
            channel_id=channel.id,
            name=f"{getpass.getuser()} (visualizer {self._orchestrator_session_id[:8]})",
            external_ref=f"visualizer:{self._orchestrator_session_id}",
        )
        self._poller = OutboundRowPoller(
            gateway=self._gateway,
            participant_id=user.id,
            deliver=self._deliver,
        )
        self._poller.start()
        self._user = user
        return user

    def _forget_opening(self, opening: asyncio.Task[ParticipantDAO]) -> None:
        """Drop the ended attempt so that a failed one is followed by a fresh one.

        Reading the exception here keeps asyncio from reporting it as never
        retrieved when every caller was cancelled.

        Args:
            opening (asyncio.Task[ParticipantDAO]): The attempt that ended.
        """
        self._opening = None
        if not opening.cancelled():
            opening.exception()

    async def _deliver(self, *, message: ChannelMessageDAO) -> bool:
        """Show a notice, then accept the row.

        A reply needs no display here: the message box shows it beside the
        message it answers. If accepting fails, the poller offers the row
        again, so a notice may be shown twice but is never lost.

        Args:
            message (ChannelMessageDAO): Pending row addressed to this user.

        Returns:
            bool: Always ``True``, once the row is accepted.
        """
        if message.message_type == "notice":
            self._show_notice(message.message_contents)
        await self._gateway.accept(message_id=message.id)
        return True

    async def close(self) -> None:
        """Stop receiving, close this user, then close the queue; a repeated call does nothing.

        Called by the visualizer while it quits, so queue failures are logged
        and never raised. A running opening is awaited first; otherwise it could
        register the user after this method had closed it. Queued messages stay
        queued and still reach their agents.
        """
        if self._is_closing:
            return
        self._is_closing = True
        if self._opening is not None:
            await asyncio.wait({self._opening})
        if self._poller is not None:
            await self._poller.stop()
        await self._close_user()
        await self._close_queue()

    async def _close_user(self) -> None:
        """Mark the user closed, if one was registered; log a failure."""
        if self._user is None:
            return
        try:
            await self._gateway.close_user(participant_id=self._user.id)
        except Exception as exc:  # noqa: BLE001 — quitting must complete
            log_warning(msg="visualizer_user_close_failed", error_type=type(exc).__name__)

    async def _close_queue(self) -> None:
        """Close the gateway; log a failure."""
        try:
            await self._gateway.close()
        except Exception as exc:  # noqa: BLE001 — quitting must complete
            log_warning(msg="visualizer_queue_close_failed", error_type=type(exc).__name__)
