"""SessionSettingsApplier — keeps a session's settings log in step with the session (113.a.2.5).

The owner process holds the only ``SloAgentSession``, so only it can change the
session's model and reasoning level. This applier does two jobs for one poller:

* ``record_if_changed`` publishes the session's current settings as a
  ``configured`` row whenever they differ from the last published value;
* ``apply`` settles one pending ``configure`` row (a settings request) as
  applied or refused, asking the session's own methods to make the change;
* ``command_change`` wraps a slash command so the change it makes is published
  under the command row's id, never claimed by a poller tick first.

The applier never validates models itself: ``SloAgentSession`` owns those rules.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Callable, Optional, TYPE_CHECKING
from uuid import UUID, uuid4

from config.logger import log_error, log_warning

from src.agents.model_catalog.dao import ReasoningLevel
from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
from src.channels.dao import (
    ChannelMessageDAO,
    NewMessageDAO,
    SessionSettingsChangeDAO,
    SessionSettingsDAO,
)
from src.channels.errors import RecipientClosedError
from src.channels.gateway import ChannelGateway

if TYPE_CHECKING:
    from src.agents.slo_agent.sessions.service import ReasoningLevelSwitchOutcomeDAO, SloAgentSession

__all__ = ["SessionSettingsApplier"]

_UNREADABLE_REQUEST_MESSAGE: str = "This settings request could not be read."
_SESSION_FAILURE_MESSAGE: str = "Slo could not change the settings."
_REFUSED_REASON: str = "refused"


class SessionSettingsApplier:
    """Records and applies one session's settings (one per poller)."""

    def __init__(
        self,
        *,
        gateway: ChannelGateway,
        session: "SloAgentSession",
        participant_id: UUID,
        on_settings_changed: Optional[Callable[[], None]] = None,
    ) -> None:
        """Bind the applier to one session and its agent participant.

        Args:
            gateway (ChannelGateway): The shared queue API.
            session (SloAgentSession): The session whose settings are served.
            participant_id (UUID): The session's agent participant, which is also
                its conversation id; sender and recipient of every settings record.
            on_settings_changed (Optional[Callable[[], None]]): Called once
                after a request changed the session's settings (the TUI
                refreshes its title bar). ``None`` calls nothing.
        """
        self._gateway: ChannelGateway = gateway
        self._session: "SloAgentSession" = session
        self._participant_id: UUID = participant_id
        self._on_settings_changed: Optional[Callable[[], None]] = on_settings_changed
        self._last_recorded: Optional[SessionSettingsDAO] = None
        self._last_recorded_known: bool = False
        # Serialises compare-then-publish: a poller tick, a command task and a settled request can
        # meet the same change, and it must reach the log and the chat once.
        self._publish_lock: asyncio.Lock = asyncio.Lock()
        # Commands between changing the session and publishing the change. While any is in
        # flight, ``record_if_changed`` leaves the change to the command (113.a.2.7 A4).
        self._commands_in_flight: int = 0

    async def record_if_changed(self, *, change_request_id: Optional[str] = None) -> None:
        """Write a settings record when the session's settings differ from the last one written.

        WHAT: Publishes the owner's in-memory settings as a ``configured`` row and, when a
            previous value was known, the matching ``session_settings_changed`` history line.
        WHEN: On delivery start and on every poller tick. Skipped while a command runs inside
            ``command_change``: that command publishes the change under its own row id, and a
            skipped tick is retried on the next one.
        A failed write is logged and retried on the next tick; it never raises.

        Args:
            change_request_id (Optional[str]): Idempotency key of the settings line, such as a
                command row id. ``None`` uses a fresh uuid (a TUI keyboard change).
        """
        async with self._publish_lock:
            if self._commands_in_flight > 0:
                return
            await self._publish_if_changed(change_request_id=change_request_id)

    @asynccontextmanager
    async def command_change(self, *, command_id: str) -> AsyncIterator[None]:
        """Run one slash command, then publish any settings it changed under its row id.

        WHAT: From entry until the command's own publish, ``record_if_changed`` skips, so a
            poller tick cannot publish the command's change first under a fresh uuid (the
            desktop matches its settings receipt by the command row id, 113.a.2.7 A4). The
            publish lock is not held while the command runs, so slow model preparation never
            stalls a tick. A command that raises publishes nothing; the next tick does.
        WHO: ``ChannelCommandRunner`` wraps every dispatched command.

        Args:
            command_id (str): The command row's id, the settings line's idempotency key.

        Yields:
            None: The command runs in the body.
        """
        self._commands_in_flight += 1
        try:
            yield
            async with self._publish_lock:
                await self._publish_if_changed(change_request_id=command_id)
        finally:
            self._commands_in_flight -= 1

    async def _publish_if_changed(self, *, change_request_id: Optional[str]) -> None:
        """Publish the session's settings and their line when they differ from the last record.

        Precondition: the caller holds ``_publish_lock``. A failed write is logged; it never raises.

        Args:
            change_request_id (Optional[str]): Idempotency key of the settings line; ``None``
                uses a fresh uuid.
        """
        try:
            current: SessionSettingsDAO = self._session.current_settings()
            previous: Optional[SessionSettingsDAO] = await self._recorded_settings()
            if current == previous:
                return
            await self._gateway.record_session_settings(session_id=self._participant_id, settings=current)
            self._remember_recorded(settings=current)
            await self._record_settings_line(
                previous=previous, current=current, request_id=change_request_id or str(uuid4())
            )
        except Exception as exc:  # noqa: BLE001 -- recording is best-effort; the next tick retries
            log_warning(msg=f"session settings record failed; retried on the next tick: {exc}")

    async def apply(self, *, request: ChannelMessageDAO) -> None:
        """Apply one settings request to the idle session and settle it as applied or refused.

        Precondition: the poller calls this only while the session is idle.

        Args:
            request (ChannelMessageDAO): A pending ``configure`` row.
        """
        settings_before: SessionSettingsDAO = self._session.current_settings()
        refusal_message: Optional[str] = await self._change_session_settings(request=request)
        if refusal_message is None:
            await self._settle_as_applied(request=request)
        else:
            await self._settle_as_refused(request=request, refusal_message=refusal_message)
        if self._session.current_settings() != settings_before:
            self._notify_settings_changed()

    # ------------------------------------------------------------------ decisions

    async def _change_session_settings(self, *, request: ChannelMessageDAO) -> Optional[str]:
        """Change the session as asked; return Slo's reason when it cannot be done, else ``None``.

        Args:
            request (ChannelMessageDAO): A pending ``configure`` row.

        Returns:
            Optional[str]: The refusal message, or ``None`` when every asked change took effect.
        """
        change: Optional[SessionSettingsChangeDAO] = self._readable_change(request=request)
        if change is None:
            return _UNREADABLE_REQUEST_MESSAGE
        try:
            model_refusal: Optional[str] = await self._switch_model(change=change)
            if model_refusal is not None:
                return model_refusal
            return self._switch_reasoning_level(change=change)
        except Exception as exc:  # noqa: BLE001 -- any session failure refuses the request, never the loop
            log_error(msg=f"session settings request {request.id} failed: {exc}")
            return _SESSION_FAILURE_MESSAGE

    @staticmethod
    def _readable_change(*, request: ChannelMessageDAO) -> Optional[SessionSettingsChangeDAO]:
        """Return the request's change, or ``None`` when its body cannot be read.

        Args:
            request (ChannelMessageDAO): A pending ``configure`` row.

        Returns:
            Optional[SessionSettingsChangeDAO]: The parsed change, or ``None`` for an unreadable body.
        """
        try:
            return SessionSettingsChangeDAO.from_message(message=request)
        except ValueError:
            return None

    async def _switch_model(self, *, change: SessionSettingsChangeDAO) -> Optional[str]:
        """Switch the model when asked; return the session's message when the switch did not happen.

        Args:
            change (SessionSettingsChangeDAO): The requested change.

        Returns:
            Optional[str]: The session's outcome message when the model did not change as asked,
                else ``None`` (also when no model was asked for or it is already active).
        """
        requested: Optional[str] = change.model_name
        if requested is None or requested == self._session.active_model_name:
            return None
        outcome_message: str = await self._session.prepare_model_selection(model_name=requested)
        if self._session.active_model_name == requested:
            return None
        return outcome_message

    def _switch_reasoning_level(self, *, change: SessionSettingsChangeDAO) -> Optional[str]:
        """Switch the level when asked; return a reason when the active model does not support it.

        Args:
            change (SessionSettingsChangeDAO): The requested change.

        Returns:
            Optional[str]: The refusal message for an unsupported level, else ``None``.
        """
        requested_level: Optional[ReasoningLevel] = change.reasoning_level
        if requested_level is None:
            return None
        outcome: ReasoningLevelSwitchOutcomeDAO = self._session.apply_reasoning_level(
            reasoning_level=requested_level
        )
        return None if outcome.applied else outcome.refusal_reason

    # ------------------------------------------------------------------ settlement

    async def _settle_as_applied(self, *, request: ChannelMessageDAO) -> None:
        """Accept the request and record the settings now in force, in one transaction.

        A request superseded or cancelled while the session prepared the change
        writes nothing; the settings already changed in memory are then left for
        ``record_if_changed`` to publish, so the log never falls behind the session.

        Args:
            request (ChannelMessageDAO): The ``configure`` row that was applied.
        """
        async with self._publish_lock:
            current: SessionSettingsDAO = self._session.current_settings()
            previous: Optional[SessionSettingsDAO] = await self._recorded_settings()
            if await self._gateway.apply_settings_request(request_id=request.id, settings=current):
                self._remember_recorded(settings=current)
                await self._record_settings_line(
                    previous=previous, current=current, request_id=str(request.id)
                )

    async def _record_settings_line(
        self, *, previous: Optional[SessionSettingsDAO], current: SessionSettingsDAO, request_id: str
    ) -> None:
        """Write the chat's settings line for a change just published (113.a.2.7 §4).

        Nothing is written without a previous value (the first record at poller start). A failed
        write is logged and never undoes the published settings.

        Args:
            previous (Optional[SessionSettingsDAO]): The settings published before this change.
            current (SessionSettingsDAO): The settings just published.
            request_id (str): Idempotency key of the line (the request or command row id).
        """
        if previous is None:
            return
        try:
            await self._session.record_settings_changed(
                previous=previous, current=current, request_id=request_id
            )
        except Exception as exc:  # noqa: BLE001 -- the line is display-only; settings are already published
            log_warning(msg=f"settings line record failed: {exc}")

    async def _settle_as_refused(self, *, request: ChannelMessageDAO, refusal_message: str) -> None:
        """Cancel the request as refused and store Slo's reason as its reply.

        A requester that closed meanwhile cannot receive the reply; the request
        is then cancelled alone so the poller never retries it.

        Args:
            request (ChannelMessageDAO): The ``configure`` row being refused.
            refusal_message (str): Slo's reason, stored as the reply.
        """
        refusal: NewMessageDAO = ReplyWriter.refusal_for(request=request, outcome_message=refusal_message)
        try:
            await self._gateway.refuse_settings_request(request_id=request.id, refusal=refusal)
        except RecipientClosedError:
            await self._gateway.cancel(message_id=request.id, reason=_REFUSED_REASON)

    # ------------------------------------------------------------------ state

    async def _recorded_settings(self) -> Optional[SessionSettingsDAO]:
        """Return the last settings written; the first call reads the log.

        Returns:
            Optional[SessionSettingsDAO]: The last published settings, or ``None`` when none exist.
        """
        if not self._last_recorded_known:
            self._remember_recorded(
                settings=await self._gateway.latest_session_settings(session_id=self._participant_id)
            )
        return self._last_recorded

    def _remember_recorded(self, *, settings: Optional[SessionSettingsDAO]) -> None:
        """Remember the value last known to be in the log.

        Args:
            settings (Optional[SessionSettingsDAO]): The settings now in the log, or ``None``.
        """
        self._last_recorded = settings
        self._last_recorded_known = True

    def _notify_settings_changed(self) -> None:
        """Tell the owner's UI the settings changed; a failing callback never reaches the poller."""
        if self._on_settings_changed is None:
            return
        try:
            self._on_settings_changed()
        except Exception as exc:  # noqa: BLE001 -- a UI refresh must not break delivery
            log_warning(msg=f"settings-changed callback failed: {exc}")
