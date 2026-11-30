"""HostTurnRunner: runs one accepted channel prompt row with no screen (113.a.2.4 §6.4).

It is the ``TurnRunner`` of a session host. The TUI's runner does the same drain and
maps the same terminal events, and both share ``TurnOutcomeTracker`` for that mapping.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO, TurnOutcomeTracker
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import ChannelMessageDAO

__all__ = ["HostTurnRunner"]


class HostTurnRunner:
    """Drains one prompt row through a session and reports how the turn ended."""

    def __init__(self, *, session: SloAgentSession) -> None:
        """Bind the runner to the session the host owns.

        Args:
            session (SloAgentSession): The session whose queue this runner serves.
        """
        self._session: SloAgentSession = session

    async def run(
        self,
        *,
        message: ChannelMessageDAO,
        on_started: Callable[[], Awaitable[None]],
    ) -> TurnOutcomeDAO:
        """Run one accepted prompt row to its terminal event.

        WHAT: Drains ``session.invoke`` for the row's text and channel message id. The
            first yielded event triggers ``on_started`` so the poller stamps
            ``accepted_at``; every event is observed by the outcome tracker.
        WHO: ``ChannelPoller`` calls it once per accepted prompt row, in its run task.
        WHEN: After the host has written ``ready`` and while the poller runs the row.
            A cancelled run is recorded as cancelled and the cancellation is re-raised.

        Args:
            message (ChannelMessageDAO): The accepted prompt row to run.
            on_started (Callable[[], Awaitable[None]]): Called after the first event.

        Returns:
            TurnOutcomeDAO: How the run ended and its final text.

        Raises:
            asyncio.CancelledError: Re-raised after the tracker records the cancellation.
        """
        tracker: TurnOutcomeTracker = TurnOutcomeTracker()
        started: bool = False
        try:
            async for event in self._session.invoke(
                text=message.message_contents,
                channel_message_id=message.id,
            ):
                if not started:
                    started = True
                    await on_started()
                tracker.observe(event=event)
        except asyncio.CancelledError:
            tracker.record_cancelled()
            raise
        except Exception as error:  # noqa: BLE001 — every failure becomes this turn's outcome
            tracker.record_error(started=started, error=error)
        return tracker.outcome()
