"""Runtime for ``slo channel``: one shell user talking to agents.

Text output is unchanged; ``--json`` opts into versioned records. Exit 0
means queued, accepted or replied, never implicitly finished work.
"""

from __future__ import annotations

import asyncio
import getpass
import socket
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Optional

import typer
from pydantic import ValidationError

from src.channels.adapters.registry import AdapterRegistry
from src.channels.dao import ChannelDAO, ChannelMessageDAO, NewMessageDAO, ParticipantDAO, utc_now
from src.channels.errors import (
    AdapterConfigError,
    AmbiguousAgentError,
    ChannelError,
    MessageCancelledError,
    RecipientClosedError,
    ReplyTimeoutError,
    UnknownAgentError,
    UnknownMessageError,
)
from src.channels.gateway import ChannelGateway
from src.channels.host import AdapterHost
from src.channels.protocol import ChannelAdapter
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.cli.channel_observation import ChannelPromptObserver
from src.cli.channel_wire import (
    ChannelConsole,
    ChannelJsonErrorDAO,
    JsonChannelConsole,
    Intermediates,
    TextChannelConsole,
)

__all__ = ["ChannelDispatch"]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CLOSED = 3
EXIT_UNKNOWN = 5
EXIT_TIMEOUT = 124
DEFAULT_WAIT_TIMEOUT_S = 300.0
_FOLLOW_POLL_SECONDS = 0.5
_CLOSED_REASONS: frozenset[str] = frozenset({"recipient_closed", "session_closed", "aborted"})
# Gateway failures mapped to internal_error; stdout writes are never guarded (115.a.1 §5.3).
_GATEWAY_ERRORS: tuple[type[Exception], ...] = (ChannelError, sqlite3.Error, OSError)
GatewayFactory = Callable[[], Awaitable[ChannelGateway]]


class ChannelDispatch:
    """Sync command entry points; each owns one loop and one open gateway."""

    @classmethod
    def _console(cls, *, command: str, as_json: bool) -> ChannelConsole:
        """Choose the stdout format once for the command's whole lifetime."""
        if as_json:
            if command == "agents":
                return JsonChannelConsole(command="agents")
            if command == "send":
                return JsonChannelConsole(command="send")
            return JsonChannelConsole(command="follow")
        return TextChannelConsole()

    @classmethod
    def _observer(cls, *, as_json: bool) -> Optional[ChannelPromptObserver]:
        """Construct the read-only observer for JSON commands, never for text."""
        return ChannelPromptObserver(history_store=FilesystemSessionHistoryStore()) if as_json else None

    @classmethod
    async def _intermediates(
        cls, *, observer: Optional[ChannelPromptObserver], messages: list[ChannelMessageDAO]
    ) -> Intermediates:
        """Observe only when a JSON console needs message views."""
        return await observer.observe_messages(messages=messages) if observer is not None else None

    @classmethod
    def agents(
        cls, *, as_json: bool = False, gateway_factory: GatewayFactory = ChannelGateway.default
    ) -> int:
        """List open agents, or report a queue/list failure."""
        console = cls._console(command="agents", as_json=as_json)

        async def _operation(gateway: ChannelGateway) -> int:
            try:
                agents = await gateway.list_agents(open_only=True)
            except (ChannelError, sqlite3.Error, OSError) as exc:
                return cls._internal_failure(console=console, error=exc, sent=None, reply=None)
            console.show_agents(agents=agents, now=utc_now())
            return EXIT_OK

        return cls._with_gateway(operation=_operation, gateway_factory=gateway_factory, console=console)

    @classmethod
    def send(
        cls,
        *,
        to: str,
        text: str,
        force: bool,
        wait: bool,
        timeout: Optional[float],
        as_json: bool = False,
        gateway_factory: GatewayFactory = ChannelGateway.default,
    ) -> int:
        """Send once as the CLI user; optionally wait for reply or forced acceptance.

        Raises:
            typer.BadParameter: Invalid timeout combination or prompt text.
        """
        if timeout is not None and not wait:
            raise typer.BadParameter("--timeout needs --wait", param_hint="--timeout")
        wait_timeout = (timeout if timeout is not None else DEFAULT_WAIT_TIMEOUT_S) if wait else None
        console = cls._console(command="send", as_json=as_json)
        observer = cls._observer(as_json=as_json)

        async def _operation(gateway: ChannelGateway) -> int:
            return await cls._send(
                gateway=gateway,
                to=to,
                text=text,
                force=force,
                wait_timeout=wait_timeout,
                console=console,
                observer=observer,
            )

        return cls._with_gateway(operation=_operation, gateway_factory=gateway_factory, console=console)

    @classmethod
    def follow(
        cls,
        *,
        to: str,
        history: int,
        as_json: bool = False,
        gateway_factory: GatewayFactory = ChannelGateway.default,
    ) -> int:
        """Print ordered conversation rows until closure or Ctrl+C."""
        console = cls._console(command="follow", as_json=as_json)
        observer = cls._observer(as_json=as_json)

        async def _operation(gateway: ChannelGateway) -> int:
            return await cls._follow(
                gateway=gateway, to=to, history=history, console=console, observer=observer
            )

        try:
            return cls._with_gateway(operation=_operation, gateway_factory=gateway_factory, console=console)
        except KeyboardInterrupt:
            return EXIT_OK

    @classmethod
    def run_adapter(
        cls, *, builtin: Optional[str], reference: Optional[str], config_path: Optional[Path]
    ) -> int:
        """Run a foreground adapter; retain its existing text-only contract."""
        try:
            adapter: ChannelAdapter = AdapterRegistry.load(
                builtin=builtin, reference=reference, config_path=config_path
            )
        except AdapterConfigError as exc:
            typer.echo(f"config error: {exc}", err=True)
            return EXIT_FAILED

        async def _operation(gateway: ChannelGateway) -> int:
            return await AdapterHost(adapter=adapter, gateway=gateway).run()

        return cls._with_gateway(
            operation=_operation, gateway_factory=ChannelGateway.default, console=TextChannelConsole()
        )

    @classmethod
    def _with_gateway(
        cls,
        *,
        operation: Callable[[ChannelGateway], Awaitable[int]],
        gateway_factory: GatewayFactory,
        console: ChannelConsole,
    ) -> int:
        """Open the queue once and close it even on cancellation or failure."""

        async def _run() -> int:
            try:
                gateway = await gateway_factory()
            except (sqlite3.Error, OSError) as exc:
                typer.echo(f"channel queue unavailable: {exc}", err=True)
                console.show_failure(
                    error=ChannelJsonErrorDAO(
                        code="queue_unavailable", message="The channel queue could not be opened."
                    ),
                    sent=None,
                    reply=None,
                )
                return EXIT_FAILED
            try:
                return await operation(gateway)
            finally:
                await gateway.close()

        return asyncio.run(_run())

    @classmethod
    def _internal_failure(
        cls,
        *,
        console: ChannelConsole,
        error: Exception,
        sent: Optional[ChannelMessageDAO],
        reply: Optional[ChannelMessageDAO],
        message: str = "The channel command failed; see stderr.",
    ) -> int:
        """Keep text exceptions intact; JSON diagnoses only the exception class."""
        if isinstance(console, JsonChannelConsole):
            typer.echo(f"channel command failed: {type(error).__name__}", err=True)
        console.show_internal_failure(error=error, sent=sent, reply=reply, message=message)
        return EXIT_FAILED

    @classmethod
    async def _internal_failure_with_observation(
        cls,
        *,
        console: ChannelConsole,
        error: Exception,
        sent: ChannelMessageDAO,
        reply: Optional[ChannelMessageDAO],
        observer: Optional[ChannelPromptObserver],
        message: str,
    ) -> int:
        """Preserve the saved row while reporting a safe post-failure snapshot."""
        intermediates = await cls._intermediates(
            observer=observer, messages=[sent] + ([reply] if reply is not None else [])
        )
        if isinstance(console, JsonChannelConsole):
            typer.echo(f"channel command failed: {type(error).__name__}", err=True)
            console.show_internal_failure(
                error=error, sent=sent, reply=reply, message=message, intermediates=intermediates
            )
        else:
            console.show_internal_failure(error=error, sent=sent, reply=reply, message=message)
        return EXIT_FAILED

    @classmethod
    async def _send(
        cls,
        *,
        gateway: ChannelGateway,
        to: str,
        text: str,
        force: bool,
        wait_timeout: Optional[float],
        console: ChannelConsole,
        observer: Optional[ChannelPromptObserver],
    ) -> int:
        """Resolve, validate and insert exactly one prompt before optional waiting."""
        try:
            agent = await gateway.resolve_agent(prefix=to)
        except (UnknownAgentError, AmbiguousAgentError) as exc:
            return cls._report_unknown_agent(error=exc, console=console)
        except _GATEWAY_ERRORS as exc:
            return cls._internal_failure(console=console, error=exc, sent=None, reply=None)
        if agent.status != "open":
            return cls._report_closed(agent=agent, console=console)
        try:
            channel, user = await cls._register_cli_user(gateway=gateway)
        except _GATEWAY_ERRORS as exc:
            return cls._internal_failure(console=console, error=exc, sent=None, reply=None)
        new = cls._build_prompt(user=user, channel=channel, agent=agent, text=text, force=force)
        try:
            sent = await gateway.send(new=new)
        except RecipientClosedError:
            return cls._report_closed(agent=agent, console=console)
        except _GATEWAY_ERRORS as exc:
            return cls._internal_failure(console=console, error=exc, sent=None, reply=None)
        console.show_queued(sent=sent, forced=force)
        if wait_timeout is None:
            intermediates = await cls._intermediates(observer=observer, messages=[sent])
            if observer is not None:
                console.finish(sent=sent, intermediates=intermediates)
            else:
                console.finish(sent=sent)
            return EXIT_OK
        return await cls._wait(
            gateway=gateway,
            sent=sent,
            forced=force,
            timeout=wait_timeout,
            console=console,
            observer=observer,
        )

    @classmethod
    def _build_prompt(
        cls, *, user: ParticipantDAO, channel: ChannelDAO, agent: ParticipantDAO, text: str, force: bool
    ) -> NewMessageDAO:
        """Validate text after the existing CLI identity upsert."""
        try:
            return NewMessageDAO(
                sender_id=user.id,
                recipient_id=agent.id,
                message_contents=text,
                channel_id=channel.id,
                force=force,
            )
        except ValidationError:
            raise typer.BadParameter("TEXT must be 1 to 65536 characters", param_hint="TEXT") from None

    @classmethod
    async def _refresh(cls, *, gateway: ChannelGateway, row: ChannelMessageDAO) -> ChannelMessageDAO:
        """Best-effort readback; never lose the inserted identifier or alter an outcome."""
        try:
            return await gateway.find_message(message_id=row.id) or row
        except (ChannelError, sqlite3.Error, OSError):
            return row

    @classmethod
    async def _wait(
        cls,
        *,
        gateway: ChannelGateway,
        sent: ChannelMessageDAO,
        forced: bool,
        timeout: float,
        console: ChannelConsole,
        observer: Optional[ChannelPromptObserver],
    ) -> int:
        """Observe wait outcomes; only an actual reply is accepted by this command."""
        try:
            if forced:
                received = await gateway.wait_for_acceptance(message_id=sent.id, timeout=timeout)
            else:
                received = await gateway.wait_for_reply(message_id=sent.id, timeout=timeout)
        except ReplyTimeoutError:
            typer.echo(f"no reply within {timeout:g} s (the message stays queued)", err=True)
            refreshed = await cls._refresh(gateway=gateway, row=sent)
            intermediates = await cls._intermediates(observer=observer, messages=[refreshed])
            console.show_wait_ended(
                status="timeout",
                sent=refreshed,
                intermediates=intermediates,
                error=ChannelJsonErrorDAO(
                    code="timeout",
                    message="No reply or acceptance arrived within the wait timeout; the message stays queued.",
                ),
            )
            return EXIT_TIMEOUT
        except MessageCancelledError as cancelled:
            typer.echo(f"message cancelled ({cancelled.reason})", err=True)
            refreshed = await cls._refresh(gateway=gateway, row=sent)
            intermediates = await cls._intermediates(observer=observer, messages=[refreshed])
            console.show_wait_ended(
                status="cancelled",
                sent=refreshed,
                intermediates=intermediates,
                error=ChannelJsonErrorDAO(
                    code="cancelled", message=f"The message was cancelled ({cancelled.reason})."
                ),
            )
            return EXIT_CLOSED if cancelled.reason in _CLOSED_REASONS else EXIT_FAILED
        except _GATEWAY_ERRORS as exc:
            return await cls._internal_failure_with_observation(
                console=console,
                error=exc,
                sent=sent,
                reply=None,
                observer=observer,
                message=(
                    "The sent message is no longer in the queue."
                    if isinstance(exc, UnknownMessageError)
                    else "The channel command failed; see stderr."
                ),
            )
        if forced:
            accepted = await cls._refresh(gateway=gateway, row=received)
            accepted_intermediates = await cls._intermediates(observer=observer, messages=[accepted])
            console.show_accepted(accepted=accepted, intermediates=accepted_intermediates)
            return EXIT_OK
        reply = received
        console.show_reply_received(reply=reply)
        try:
            await gateway.accept(message_id=reply.id)
        except _GATEWAY_ERRORS as exc:
            return await cls._internal_failure_with_observation(
                console=console,
                error=exc,
                sent=sent,
                reply=reply,
                observer=observer,
                message="The reply was read but could not be marked accepted.",
            )
        refreshed = await cls._refresh(gateway=gateway, row=sent)
        refreshed_reply = await cls._refresh(gateway=gateway, row=reply)
        intermediates = await cls._intermediates(observer=observer, messages=[refreshed, refreshed_reply])
        console.show_replied(sent=refreshed, reply=refreshed_reply, intermediates=intermediates)
        return EXIT_OK

    @classmethod
    async def _follow(
        cls,
        *,
        gateway: ChannelGateway,
        to: str,
        history: int,
        console: ChannelConsole,
        observer: Optional[ChannelPromptObserver],
    ) -> int:
        """Page from the printed cursor; emit a closure or last error line."""
        try:
            agent = await gateway.resolve_agent(prefix=to)
        except (UnknownAgentError, AmbiguousAgentError) as exc:
            return cls._report_unknown_agent(error=exc, console=console)
        except _GATEWAY_ERRORS as exc:
            return cls._internal_failure(console=console, error=exc, sent=None, reply=None)
        try:
            cursor = max(0, await gateway.last_message_index(agent_session_id=agent.id) - max(0, history))
        except _GATEWAY_ERRORS as exc:
            return cls._internal_failure(console=console, error=exc, sent=None, reply=None)
        while True:
            try:
                rows = await gateway.list_conversation_messages(agent_session_id=agent.id, after_index=cursor)
            except _GATEWAY_ERRORS as exc:
                return cls._internal_failure(console=console, error=exc, sent=None, reply=None)
            intermediates = await cls._intermediates(observer=observer, messages=rows) if rows else None
            for row in rows:
                if observer is not None:
                    console.show_follow_row(row=row, intermediates=intermediates)
                else:
                    console.show_follow_row(row=row)
                cursor = row.message_index
            if rows:
                continue
            try:
                current = await gateway.find_participant(participant_id=agent.id)
            except _GATEWAY_ERRORS as exc:
                return cls._internal_failure(console=console, error=exc, sent=None, reply=None)
            if current is None or current.status != "open":
                console.show_agent_closed(agent=agent)
                return EXIT_OK
            await asyncio.sleep(_FOLLOW_POLL_SECONDS)

    @classmethod
    def _report_unknown_agent(
        cls, *, error: UnknownAgentError | AmbiguousAgentError, console: ChannelConsole
    ) -> int:
        """Report an unresolvable prefix, preserving the historical stderr and exit path."""
        typer.echo(f"{error} (slo channel agents lists them)", err=True)
        sentence = (
            "Several agents match the --to prefix."
            if isinstance(error, AmbiguousAgentError)
            else "No agent matches the --to prefix."
        )
        console.show_failure(
            error=ChannelJsonErrorDAO(code="unknown_agent", message=sentence), sent=None, reply=None
        )
        return EXIT_UNKNOWN

    @classmethod
    async def _register_cli_user(cls, *, gateway: ChannelGateway) -> tuple[ChannelDAO, ParticipantDAO]:
        """Upsert the existing shell user and CLI channel."""
        channel_name = f"cli@{socket.gethostname()}"
        channel = await gateway.register_channel(
            kind="cli",
            name=channel_name,
            channel_id=ChannelGateway.stable_channel_id(kind="cli", name=channel_name),
        )
        login = getpass.getuser()
        user = await gateway.register_user(channel_id=channel.id, name=f"{login} (cli)", external_ref=login)
        return channel, user

    @classmethod
    def _report_closed(cls, *, agent: ParticipantDAO, console: ChannelConsole) -> int:
        """Reject a closed recipient without inserting a message."""
        typer.echo(f"agent {agent.name} ({str(agent.id)[:8]}) has finished", err=True)
        console.show_failure(
            error=ChannelJsonErrorDAO(code="recipient_closed", message="The agent's session has finished."),
            sent=None,
            reply=None,
        )
        return EXIT_CLOSED
