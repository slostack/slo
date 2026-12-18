"""SidebarTurnRunner — runs one queued sidebar prompt and forwards its events (spec 120.a.3)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Optional, Protocol

from config.logger import log_error
from src.agents.slo_agent.channel_delivery.turn_runner import (
    FAILED_RUN_EVENT_KINDS,
    TurnOutcomeDAO,
    TurnOutcomeTracker,
)
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import ChannelMessageDAO
from src.tui.channel.adapter import ChannelRowObserver

__all__ = ["SidebarTurnPresenter", "SidebarTurnRunner"]


class SidebarTurnPresenter(Protocol):
    """Where a running sidebar turn shows itself and where the sidebar's phase follows it."""

    async def begin_turn(self, *, text: str) -> None:
        """A turn started with this prompt text."""
        ...

    async def present_event(self, *, event: AgentStreamEventDAO) -> None:
        """One live event of the running turn."""
        ...

    async def end_turn(self, *, outcome: TurnOutcomeDAO, failure_already_shown: bool) -> None:
        """The turn ended; ``failure_already_shown`` is true when a failed event was presented."""
        ...


class SidebarTurnRunner:
    """Runs queued rows through the sidebar session; implements the ``TurnRunner`` protocol."""

    def __init__(
        self,
        *,
        session: SloAgentSession,
        presenter: SidebarTurnPresenter,
        observer: Optional[ChannelRowObserver] = None,
    ) -> None:
        """Bind the sidebar session and the presenter.

        Args:
            session (SloAgentSession): The sidebar's own session.
            presenter (SidebarTurnPresenter): Receives the turn's start, events and end.
            observer (Optional[ChannelRowObserver]): Told about each row before it runs, so workflow
                state is current when a report starts a turn. Defaults to None.
        """
        self._observer: Optional[ChannelRowObserver] = observer
        self._session: SloAgentSession = session
        self._presenter: SidebarTurnPresenter = presenter

    async def run(
        self, *, message: ChannelMessageDAO, on_started: Callable[[], Awaitable[None]]
    ) -> TurnOutcomeDAO:
        """Run one accepted row to its terminal event.

        Args:
            message (ChannelMessageDAO): The accepted prompt row.
            on_started (Callable[[], Awaitable[None]]): Called after the first event.

        Returns:
            TurnOutcomeDAO: How the turn ended.
        """
        tracker: TurnOutcomeTracker = TurnOutcomeTracker()
        started: bool = False
        saw_failed_event: bool = False
        if self._observer is not None:
            await self._observer(message=message)
        await self._presenter.begin_turn(text=message.message_contents)
        try:
            async for event in self._session.invoke(
                text=message.message_contents, channel_message_id=message.id
            ):
                if not started:
                    started = True
                    await on_started()
                saw_failed_event = saw_failed_event or event.kind in FAILED_RUN_EVENT_KINDS
                tracker.observe(event=event)
                await self._presenter.present_event(event=event)
        except asyncio.CancelledError:
            tracker.record_cancelled()
            if not started:
                # The operator saw this prompt start and stopped it; left unaccepted it would run again.
                await on_started()
        except Exception as error:  # noqa: BLE001 - one failed turn never ends the sidebar
            log_error(msg="sidebar_answer_failed")
            tracker.record_error(started=started, error=error)
        await self._presenter.end_turn(outcome=tracker.outcome(), failure_already_shown=saw_failed_event)
        return tracker.outcome()
