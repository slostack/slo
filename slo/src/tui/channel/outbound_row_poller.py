"""OutboundRowPoller — read the rows sent to one user and hand each to its delivery.

An agent's reply or notice is a queue row addressed to a person. Nobody pushes
it: each process that owns a user looks for such rows itself. The main app and
the workflow visualizer both do so through this poller; what showing and
accepting a row means stays with the injected ``OutboundRowDelivery``.
"""

from __future__ import annotations

import asyncio
from typing import Optional, Protocol
from uuid import UUID

from config.logger import log_warning
from src.channels.dao import ChannelMessageDAO
from src.channels.gateway import ChannelGateway

__all__ = ["OUTBOUND_POLL_SECONDS", "OutboundRowDelivery", "OutboundRowPoller"]

OUTBOUND_POLL_SECONDS: float = 0.5
"""How often a user's pending rows are read."""


class OutboundRowDelivery(Protocol):
    """Show one row to its user and accept it."""

    async def __call__(self, *, message: ChannelMessageDAO) -> bool:
        """Deliver one row; a row left unaccepted is offered again on the next pass.

        Args:
            message (ChannelMessageDAO): Pending row addressed to the user.

        Returns:
            bool: ``True`` once the row is shown (or needs no display) and accepted.
        """
        ...


class OutboundRowPoller:
    """Pass each pending row of one user to a delivery, until stopped.

    Owns one background task. The gateway and the delivery are borrowed: the
    owner stops the poller before it closes either.
    """

    def __init__(
        self,
        *,
        gateway: ChannelGateway,
        participant_id: UUID,
        deliver: OutboundRowDelivery,
        poll_seconds: float = OUTBOUND_POLL_SECONDS,
    ) -> None:
        """Bind the poller to one user without starting it.

        Args:
            gateway (ChannelGateway): Open queue gateway to read from.
            participant_id (UUID): User whose pending rows are read.
            deliver (OutboundRowDelivery): Shows and accepts one row.
            poll_seconds (float, optional): Pause between two passes, in
                seconds. Defaults to ``OUTBOUND_POLL_SECONDS``.
        """
        self._gateway: ChannelGateway = gateway
        self._participant_id: UUID = participant_id
        self._deliver: OutboundRowDelivery = deliver
        self._poll_seconds: float = poll_seconds
        self._task: Optional[asyncio.Task[None]] = None

    def start(self) -> None:
        """Start the background task; a second call while it runs does nothing."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._poll_until_cancelled())

    async def stop(self) -> None:
        """Cancel the task and wait for it to end; safe before start and when repeated."""
        task: Optional[asyncio.Task[None]] = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _poll_until_cancelled(self) -> None:
        """Deliver the pending rows, pause, and repeat; only cancellation ends the loop."""
        while True:
            try:
                await self._deliver_pending_rows()
            except Exception as exc:  # noqa: BLE001 — delivery must survive a bad row
                log_warning(msg="channel_outbound_delivery_failed", error_type=type(exc).__name__)
            await asyncio.sleep(self._poll_seconds)

    async def _deliver_pending_rows(self) -> None:
        """Deliver every pending row in order; a failure leaves the rest for the next pass."""
        rows: list[ChannelMessageDAO] = await self._gateway.list_pending_outbound_messages(
            recipient_ids=[self._participant_id],
        )
        for row in rows:
            await self._deliver(message=row)
