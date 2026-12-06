"""Reusable real-channel responder for CLI and history journeys."""

from __future__ import annotations

import asyncio
import threading
from typing import Optional, Protocol
from uuid import UUID

from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.channels.dao import ChannelMessageDAO
from src.channels.gateway import ChannelGateway


class HistoryWriter(Protocol):
    """Appends history for an accepted row through the real store."""

    async def __call__(self, *, message: ChannelMessageDAO) -> None: ...


class AgentResponder:
    """Plays one agent in a thread with its own loop and connection.

    Normal prompts are accepted and answered with the real ``ReplyWriter``;
    forced prompts are only accepted (their ack is ``accepted_at``, 108.3 §2).
    ``close_after_first`` closes the agent instead of answering.
    """

    def __init__(
        self,
        *,
        agent_id: UUID,
        answer: str = "answered",
        close_instead: bool = False,
        history_writer: Optional[HistoryWriter] = None,
    ) -> None:
        self._agent_id: UUID = agent_id
        self._answer: str = answer
        self._close_instead: bool = close_instead
        self._history_writer: Optional[HistoryWriter] = history_writer
        self._stop: threading.Event = threading.Event()
        self._thread: threading.Thread = threading.Thread(
            target=lambda: asyncio.run(self._serve()), daemon=True
        )
        self.handled: list[ChannelMessageDAO] = []

    def __enter__(self) -> "AgentResponder":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join(timeout=10.0)

    async def _serve(self) -> None:
        gateway: ChannelGateway = await ChannelGateway.default()
        try:
            while not self._stop.is_set():
                for row in await gateway.list_pending_inbound_messages(recipient_id=self._agent_id):
                    await self._handle(gateway=gateway, row=row)
                await asyncio.sleep(0.05)
        finally:
            await gateway.close()

    async def _handle(self, *, gateway: ChannelGateway, row: ChannelMessageDAO) -> None:
        self.handled.append(row)
        if self._close_instead:
            await gateway.close_agent(session_id=self._agent_id, reason="recipient_closed")
            return
        await gateway.accept(message_id=row.id)
        if self._history_writer is not None:
            await self._history_writer(message=row)
        if row.forced_at is None:
            await ReplyWriter(gateway=gateway).write(
                request=row, outcome=TurnOutcomeDAO(status="completed", final_text=self._answer)
            )
