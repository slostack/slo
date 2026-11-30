"""SessionHost: owns one session's build, lease and queue with no screen (113.a.2.4 §6.2–6.3, §7.2).

The TUI does three jobs: it draws the screen, builds the session, and runs the session's
queue. A session host does the last two, so the desktop can own a session the same way a
TUI does. Both use the same lease file and the same channel poller, so the rest of Slo
cannot tell them apart.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Protocol

from config.logger import log_error, log_warning
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.session_host.protocol import (
    HostCommandFrameDAO,
    HostCommandOutcome,
    HostCommandResultFrameDAO,
    HostFrameWriter,
    HostStopReason,
    SessionHostStartOutcome,
    parse_command_frame,
    parse_shutdown_frame,
)
from src.agents.slo_agent.session_host.runner import HostTurnRunner
from src.agents.slo_agent.sessions.dao import ManualCompactionResultDAO, SessionConfigDAO
from src.agents.slo_agent.sessions.ownership import (
    SESSION_LEASE_HEARTBEAT_SECONDS,
    SESSION_LEASE_TTL_SECONDS,
    SessionOwnedElsewhereError,
    SessionOwnershipLeaseStore,
)
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.gateway import ChannelGateway

if TYPE_CHECKING:
    from src.agents.slo_agent.channel_delivery.poller import ChannelPoller

__all__ = ["SessionBuilder", "SessionConfigBuilder", "SessionHost", "build_strict_session"]


class SessionConfigBuilder(Protocol):
    """Builds a session's config for one folder and resume reference.

    Production passes ``build_host_session_config`` (src/cli/session_host_commands.py). The CLI
    layer depends on this layer, not the reverse, so the host receives the builder instead of
    importing it.
    """

    def __call__(self, *, workdir: Path, resume_session_id: Optional[str]) -> Awaitable[SessionConfigDAO]:
        """Build the config the host's session is built from.

        Args:
            workdir (Path): Project folder the session runs in.
            resume_session_id (Optional[str]): Canonical id to resume, or ``None`` for a new session.

        Returns:
            Awaitable[SessionConfigDAO]: Resolves to the session's config.
        """
        ...


class SessionBuilder(Protocol):
    """Builds the session a host serves from its config. Production passes ``build_strict_session``."""

    def __call__(self, *, config: SessionConfigDAO) -> SloAgentSession:
        """Build the session.

        Args:
            config (SessionConfigDAO): Config the host built for its folder and session.

        Returns:
            SloAgentSession: A lazily initialized session.
        """
        ...


LEASE_RENEWAL_FAILURE_LIMIT: int = 2
"""Consecutive failed renewals after which the host gives the session up as ``lease_lost``."""

_WORKDIR_INVALID_MESSAGE: str = "The project folder does not exist or is not a folder."
_SESSION_NOT_FOUND_MESSAGE: str = "The session to resume was not found."
_SESSION_BUILD_FAILED_MESSAGE: str = "The session could not be started."
_CHANNEL_UNAVAILABLE_MESSAGE: str = "The session's message queue could not be opened."


def build_strict_session(*, config: SessionConfigDAO) -> SloAgentSession:
    """Build the session a host serves, refusing a model route that is not prepared.

    A host has no screen to ask the operator about an unprepared route, so it uses the
    strict build that headless runs use (src/cli/headless.py) and reports the error.

    Args:
        config (SessionConfigDAO): Config the host built for its folder and session.

    Returns:
        SloAgentSession: A lazily initialized session.
    """
    return SloAgentSession.build(config=config)


class SessionHost:
    """Builds a session, holds its desktop lease, runs its queue, and stops them in order.

    WHAT: ``start`` builds the session, acquires its lease as a desktop owner, writes the
        session's history metadata, starts the lease heartbeat, opens the channel gateway
        and starts the session's poller, then reports ``ready``. ``shutdown`` cancels a run
        in flight, stops the poller, stops the heartbeat, releases the lease, closes the
        gateway and reports ``stopped``.
    WHO: ``slo session-host`` (src/cli/session_host_commands.py) is the production caller.
        Tests drive it with injected builders and a lease store.
    WHEN: ``start`` once, before any prompt is sent. ``serve_until_shutdown`` after
        ``ready``. ``shutdown`` once, on a shutdown frame, end of stdin, SIGTERM, or after
        the lease is lost.
    """

    def __init__(
        self,
        *,
        workdir: Path,
        resume_session_id: Optional[str],
        lease_store: SessionOwnershipLeaseStore,
        config_builder: SessionConfigBuilder,
        gateway_factory: Callable[[], ChannelGateway] = ChannelGateway.at_default_path,
        session_builder: SessionBuilder = build_strict_session,
        frame_writer: HostFrameWriter,
        heartbeat_seconds: float = SESSION_LEASE_HEARTBEAT_SECONDS,
        ttl_seconds: float = SESSION_LEASE_TTL_SECONDS,
    ) -> None:
        """Bind the host to its folder, its session and its collaborators.

        Args:
            workdir (Path): Project folder the session runs in; must exist and be a folder.
            resume_session_id (Optional[str]): Session id or name to resume, or ``None`` for a new session.
            lease_store (SessionOwnershipLeaseStore): Lease store over the history root.
            config_builder (SessionConfigBuilder): Builds the session config from ``workdir``
                and ``resume_session_id``. Production passes ``build_host_session_config``.
            gateway_factory (Callable[[], ChannelGateway], optional): Builds the unopened
                gateway. Defaults to the gateway at ``$SLO_HOME/channels/channels.db``.
            session_builder (SessionBuilder, optional): Called as ``session_builder(config=...)``.
                Defaults to the strict production build.
            frame_writer (HostFrameWriter): Writes every control frame to the protocol stdout.
            heartbeat_seconds (float, optional): Interval between lease renewals. Defaults to
                SESSION_LEASE_HEARTBEAT_SECONDS; tests pass a short interval.
            ttl_seconds (float, optional): Lease time-to-live written on each renewal. Defaults
                to SESSION_LEASE_TTL_SECONDS.
        """
        self._workdir: Path = workdir
        self._resume_session_id: Optional[str] = resume_session_id
        self._lease_store: SessionOwnershipLeaseStore = lease_store
        self._config_builder: SessionConfigBuilder = config_builder
        self._gateway_factory: Callable[[], ChannelGateway] = gateway_factory
        self._session_builder: SessionBuilder = session_builder
        self._frame_writer: HostFrameWriter = frame_writer
        self._heartbeat_seconds: float = heartbeat_seconds
        self._ttl_seconds: float = ttl_seconds
        self._session: Optional[SloAgentSession] = None
        self._session_id: Optional[str] = None
        self._owner_id: Optional[str] = None
        self._gateway: Optional[ChannelGateway] = None
        self._heartbeat_task: Optional[asyncio.Task[None]] = None
        self._heartbeat_stop: asyncio.Event = asyncio.Event()
        self._lease_lost_shutdown: Optional[asyncio.Task[None]] = None
        self._shutdown_started: bool = False
        self._start_settled: asyncio.Event = asyncio.Event()
        self._start_settled.set()
        self._shutdown_finished: asyncio.Event = asyncio.Event()
        self._stop_reason: Optional[HostStopReason] = None
        self._command_results_by_id: dict[str, HostCommandResultFrameDAO] = {}

    async def start(self) -> SessionHostStartOutcome:
        """Build the session, take its lease, start its queue, and report how it went.

        WHAT: Checks the folder and the resume reference before anything is built, so a bad
            request never writes a lease. Then builds the session and acquires the lease as a
            desktop owner. Each later step that fails undoes the steps before it. Each
            outcome is written as one frame and returned.
        WHO: ``run_session_host`` calls it once, before it reads any prompt.
        WHEN: First. The desktop sends prompts only after ``ready``: a closed durable
            inbox refuses operator prompts, so a prompt sent earlier would be refused.

        Returns:
            SessionHostStartOutcome: The ``ready``, ``owned_elsewhere`` or ``failed`` frame
                that was written.

        Raises:
            BaseException: Whatever stopped the write of ``ready``, after the start was undone.
        """
        # A shutdown requested meanwhile (a lost lease) waits for this to settle, so ``stopped``
        # is always the last frame and never races the queue start.
        self._start_settled.clear()
        try:
            return await self._build_claim_and_start()
        finally:
            self._start_settled.set()

    async def _build_claim_and_start(self) -> SessionHostStartOutcome:
        """Check the request, build the session, then claim it and start its queue.

        Returns:
            SessionHostStartOutcome: The ``ready``, ``owned_elsewhere`` or ``failed`` frame
                that was written.

        Raises:
            BaseException: Whatever stopped the write of ``ready``, after the start was undone.
        """
        if not self._workdir.is_dir():
            return await self._frame_writer.write_failed(
                code="workdir_invalid", message=_WORKDIR_INVALID_MESSAGE
            )
        try:
            resume_session_id: Optional[str] = await self._resolve_resume_session_id()
        except ValueError:
            # Unknown and ambiguous references both fail here; the desktop shows one message for either.
            return await self._frame_writer.write_failed(
                code="session_not_found", message=_SESSION_NOT_FOUND_MESSAGE
            )
        try:
            session: SloAgentSession = await self._build_session(resume_session_id=resume_session_id)
        except Exception as error:  # noqa: BLE001 — every build failure becomes one generic frame
            log_error(msg="session host could not build its session", e=error)
            return await self._frame_writer.write_failed(
                code="session_build_failed", message=_SESSION_BUILD_FAILED_MESSAGE
            )
        return await self._claim_and_start(session=session)

    async def serve_until_shutdown(self, *, reader: asyncio.StreamReader) -> HostStopReason:
        """Wait until the host stops and return the reason it stopped.

        WHAT: Reads control lines from stdin in a watch task. A shutdown frame or the end of
            stdin calls ``shutdown``. A shutdown that starts elsewhere (SIGTERM, lost lease)
            ends the wait too.
        WHO: ``run_session_host`` calls it once the host has reported ``ready``.
        WHEN: From ``ready`` until ``shutdown`` has written ``stopped``.

        Args:
            reader (asyncio.StreamReader): Stream connected to the host's stdin.

        Returns:
            HostStopReason: The reason the host stopped.

        Raises:
            RuntimeError: The shutdown finished without recording a reason.
        """
        stdin_watch: asyncio.Task[None] = asyncio.create_task(self._shutdown_on_stdin_request(reader=reader))
        try:
            await self._shutdown_finished.wait()
        finally:
            stdin_watch.cancel()
            await asyncio.gather(stdin_watch, return_exceptions=True)
        if self._stop_reason is None:
            raise RuntimeError("Session host stopped without a reason.")
        return self._stop_reason

    async def shutdown(self, *, reason: HostStopReason) -> None:
        """Stop the session and write ``stopped``. Runs once; later calls wait for the first.

        WHAT: 1) Cancels a run in flight. ``stop_channel_delivery`` waits for the run instead
            of cancelling it, so the host would otherwise stay open behind a model call.
            The cancelled run is recorded as ``run_aborted``. 2) Stops the poller with the
            TUI's reason, ``session_closed``. Queued rows stay pending, except operator rows,
            which a durable close cancels (108.3 §6). After a lost lease the agent participant
            stays open, because another owner now holds it. 3) Stops the heartbeat and
            releases this host's lease. 4) Closes the gateway. 5) Writes ``stopped{reason}``.
        WHO: ``serve_until_shutdown`` (stdin), the CLI's SIGTERM handler, and the heartbeat
            when the lease is lost.
        WHEN: Once per host, after ``ready``. A shutdown requested while ``start`` is still
            running (the heartbeat runs from the claim on) first waits for ``start`` to settle.
            Stopping a poller that is still starting would leave its loop on a closed gateway.

        Args:
            reason (HostStopReason): Why the host stops; reported in the ``stopped`` frame.
        """
        if self._shutdown_started:
            await self._shutdown_finished.wait()
            return
        self._shutdown_started = True
        self._stop_reason = reason
        try:
            await self._start_settled.wait()
            await self._stop_session_delivery(close_participant=reason != "lease_lost")
            await self._frame_writer.write_stopped(reason=reason)
        finally:
            self._shutdown_finished.set()

    async def _resolve_resume_session_id(self) -> Optional[str]:
        """Resolve the resume reference to a canonical session id, or ``None`` for a new session.

        Returns:
            Optional[str]: The canonical session id, or ``None``.

        Raises:
            ValueError: The reference matches no session, or more than one.
        """
        if self._resume_session_id is None:
            return None
        return await FilesystemSessionHistoryStore().resolve_session_reference(
            reference=self._resume_session_id
        )

    async def _build_session(self, *, resume_session_id: Optional[str]) -> SloAgentSession:
        """Build the session from the config the injected config builder produces.

        Args:
            resume_session_id (Optional[str]): Canonical id to resume, or ``None``.

        Returns:
            SloAgentSession: The built session.
        """
        config: SessionConfigDAO = await self._config_builder(
            workdir=self._workdir,
            resume_session_id=resume_session_id,
        )
        return self._session_builder(config=config)

    async def _claim_and_start(self, *, session: SloAgentSession) -> SessionHostStartOutcome:
        """Take the session's lease, write its metadata, then start its queue.

        The metadata is written only after the lease is held. A host that is refused as
        owned elsewhere must not write into the other window's session.

        Args:
            session (SloAgentSession): The built session to own.

        Returns:
            SessionHostStartOutcome: The frame written for the claim's outcome.
        """
        owner_id: str = SessionOwnershipLeaseStore.default_owner_id(owner_kind="desktop")
        try:
            await self._lease_store.acquire(
                session_id=session.session_id,
                owner_id=owner_id,
                ttl_seconds=self._ttl_seconds,
                owner_kind="desktop",
            )
        except SessionOwnedElsewhereError:
            return await self._frame_writer.write_owned_elsewhere(session_id=session.session_id)
        except Exception as error:  # noqa: BLE001 — an unreadable lease store is a start failure
            log_error(msg="session host could not acquire the session lease", e=error)
            return await self._frame_writer.write_failed(
                code="session_build_failed", message=_SESSION_BUILD_FAILED_MESSAGE
            )
        self._session = session
        self._session_id = session.session_id
        self._owner_id = owner_id
        self._heartbeat_task = asyncio.create_task(
            self._renew_lease_until_stopped(session_id=session.session_id, owner_id=owner_id)
        )
        try:
            await session.ensure_history_session()
        except Exception as error:  # noqa: BLE001 — undo the claim; every failure becomes one frame
            log_error(msg="session host could not write the session's metadata", e=error)
            await self._stop_session_delivery(close_participant=True)
            return await self._frame_writer.write_failed(
                code="session_build_failed", message=_SESSION_BUILD_FAILED_MESSAGE
            )
        return await self._open_queue_and_report_ready(session=session, owner_id=owner_id)

    async def _open_queue_and_report_ready(
        self,
        *,
        session: SloAgentSession,
        owner_id: str,
    ) -> SessionHostStartOutcome:
        """Open the gateway, start the poller and write ``ready``, undoing the start if any step fails.

        Args:
            session (SloAgentSession): The session whose poller starts.
            owner_id (str): The lease's owner id, reported in ``ready``.

        Returns:
            SessionHostStartOutcome: ``ready``, or ``failed`` after the start was undone.

        Raises:
            BaseException: Whatever stopped the write of ``ready``, after the start was undone.
        """
        try:
            await self._start_queue(session=session)
        except Exception as error:  # noqa: BLE001 — a broken queue fails the start, it never escapes
            log_error(msg="session host could not start its message queue", e=error)
            await self._stop_session_delivery(close_participant=True)
            return await self._frame_writer.write_failed(
                code="channel_unavailable", message=_CHANNEL_UNAVAILABLE_MESSAGE
            )
        try:
            return await self._frame_writer.write_ready(session_id=session.session_id, owner_id=owner_id)
        except BaseException:
            # ``ready`` never reached the desktop, so the start is undone before the error leaves.
            await self._stop_session_delivery(close_participant=True)
            raise

    async def _start_queue(self, *, session: SloAgentSession) -> None:
        """Open this host's gateway and start the session's poller.

        The gateway is recorded before it opens, so an open that fails is still closed by the undo.

        Args:
            session (SloAgentSession): The session whose poller starts.
        """
        self._gateway = self._gateway_factory()
        await self._gateway.open()
        await session.start_channel_delivery(
            gateway=self._gateway,
            runner=HostTurnRunner(session=session),
            durable_inbox=True,
            handle_slash_commands=True,
        )

    async def _stop_session_delivery(self, *, close_participant: bool) -> None:
        """Cancel the run in flight, stop the poller, then release the lease and close the gateway.

        A failure stopping the poller is logged and never prevents the lease release or the
        gateway close, so the next owner can take over.

        Args:
            close_participant (bool): ``False`` leaves the agent participant open for a successor
                owner (a lost lease); ``True`` closes it and cancels its operator prompts.
        """
        try:
            if self._session is not None:
                self._cancel_running_turn(session=self._session)
                await self._session.stop_channel_delivery(
                    reason="session_closed",
                    close_participant=close_participant,
                )
        except Exception as error:  # noqa: BLE001 — shutdown must still release the lease and report
            log_error(msg="session host could not stop its message queue cleanly", e=error)
        finally:
            await self._release_claim()
            await self._close_gateway()

    @staticmethod
    def _cancel_running_turn(*, session: SloAgentSession) -> None:
        """Cancel the session's in-flight run so shutdown does not wait for the model.

        Args:
            session (SloAgentSession): The session whose poller may be running a turn.
        """
        poller: Optional[ChannelPoller] = session.channel_poller
        if poller is not None:
            poller.cancel_current()

    async def _release_claim(self) -> None:
        """Stop the heartbeat, then release this host's lease. Releasing another owner's lease is a no-op.

        A failed release is logged, not raised. The lease then expires on its own after its
        time-to-live, and raising here would stop the host from writing ``stopped``.
        """
        await self._stop_heartbeat()
        if self._session_id is None or self._owner_id is None:
            return
        try:
            await self._lease_store.release(session_id=self._session_id, owner_id=self._owner_id)
        except Exception as error:  # noqa: BLE001 — the lease expires on its own; the stop must still report
            log_error(msg="session host could not release its lease; it expires on its own", e=error)

    async def _stop_heartbeat(self) -> None:
        """Ask the heartbeat to stop, then wait until any renewal in flight has finished.

        The heartbeat is awaited, never cancelled. A renewal runs in a worker thread that writes
        ``owner.json``. Cancelling the task would leave that thread running, and it could write
        the lease back after the release. The heartbeat leaves its loop at its next wait.

        A heartbeat that asked for the shutdown has already returned, so awaiting it is safe.
        """
        self._heartbeat_stop.set()
        task: Optional[asyncio.Task[None]] = self._heartbeat_task
        self._heartbeat_task = None
        if task is None or task is asyncio.current_task():
            return
        await asyncio.wait({task})

    async def _close_gateway(self) -> None:
        """Close the gateway this host opened, if any. A failed close is logged and not raised."""
        gateway: Optional[ChannelGateway] = self._gateway
        self._gateway = None
        if gateway is None:
            return
        try:
            await gateway.close()
        except Exception as error:  # noqa: BLE001 — the stop must still write its frame
            log_error(msg="session host could not close its message queue database", e=error)

    async def _shutdown_on_stdin_request(self, *, reader: asyncio.StreamReader) -> None:
        """Read stdin until a stop request arrives, then shut the host down with that reason.

        Args:
            reader (asyncio.StreamReader): Stream connected to the host's stdin.
        """
        while True:
            line: bytes = await self._read_control_line(reader=reader)
            if not line:
                await self.shutdown(reason="stdin_closed")
                return
            if parse_shutdown_frame(line=line) is not None:
                await self.shutdown(reason="shutdown_requested")
                return
            command: Optional[HostCommandFrameDAO] = parse_command_frame(line=line)
            if command is not None:
                await self._run_command(command=command)
                continue
            log_warning(msg="session host ignored a control line that is not a supported frame")

    @staticmethod
    async def _read_control_line(*, reader: asyncio.StreamReader) -> bytes:
        """Read one control line, dropping oversized lines.

        Args:
            reader (asyncio.StreamReader): Stream connected to the host's stdin.

        Returns:
            bytes: One line, or empty bytes at end of input.
        """
        while True:
            try:
                return await reader.readline()
            except ValueError:
                log_warning(msg="session host dropped an oversized control line")

    async def _run_command(self, *, command: HostCommandFrameDAO) -> None:
        """Execute one idempotent session command at this host's owning session.

        Args:
            command (HostCommandFrameDAO): Command request received from main.
        """
        completed: Optional[HostCommandResultFrameDAO] = self._command_results_by_id.get(command.command_id)
        if completed is not None:
            await self._frame_writer.write_command_result(
                command_id=completed.command_id,
                command=completed.command,
                outcome=completed.outcome,
                message=completed.message,
            )
            return
        result: HostCommandResultFrameDAO = await self._compact_context(command=command)
        self._command_results_by_id[command.command_id] = result

    async def _compact_context(self, *, command: HostCommandFrameDAO) -> HostCommandResultFrameDAO:
        """Compact this bound session, never queueing or cancelling an active turn.

        Args:
            command (HostCommandFrameDAO): The compact request to execute.

        Returns:
            HostCommandResultFrameDAO: Terminal feedback written to the host protocol.
        """
        session: Optional[SloAgentSession] = self._session
        if session is None:
            return await self._write_command_result(
                command=command, outcome="failed", message="The session host is not ready."
            )
        if self._is_session_busy(session=session):
            return await self._write_command_result(
                command=command,
                outcome="unavailable",
                message="Cannot compact while a prompt is running. Wait for it to finish.",
            )
        try:
            result: ManualCompactionResultDAO = await session.compact_context()
        except Exception as error:  # noqa: BLE001 — command failures must stay on the control channel
            log_error(msg="session host could not compact context", e=error)
            return await self._write_command_result(
                command=command, outcome="failed", message="Context compaction failed."
            )
        return await self._write_command_result(
            command=command,
            outcome="unavailable" if result.status == "unavailable" else "completed",
            message=result.detail or self._compaction_message(status=result.status),
        )

    async def _write_command_result(
        self,
        *,
        command: HostCommandFrameDAO,
        outcome: HostCommandOutcome,
        message: str,
    ) -> HostCommandResultFrameDAO:
        """Write the terminal result frame for ``command``.

        Args:
            command (HostCommandFrameDAO): The request the result answers.
            outcome (HostCommandOutcome): Completed, unavailable, or failed.
            message (str): User-safe feedback.

        Returns:
            HostCommandResultFrameDAO: The frame that was written.
        """
        return await self._frame_writer.write_command_result(
            command_id=command.command_id,
            command=command.command,
            outcome=outcome,
            message=message,
        )

    @staticmethod
    def _is_session_busy(*, session: SloAgentSession) -> bool:
        """Return whether this owner is currently running a turn.

        Args:
            session (SloAgentSession): Session whose queue may own a current turn.

        Returns:
            bool: True when the session or its poller has an active run.
        """
        poller: Optional[ChannelPoller] = session.channel_poller
        return session.is_running or (poller is not None and poller.busy)

    @staticmethod
    def _compaction_message(*, status: str) -> str:
        """Map a no-detail compaction result to concise command feedback.

        Args:
            status (str): Manual compaction status from the session.

        Returns:
            str: User-safe completion message.
        """
        return "Context compacted." if status == "compacted" else "Nothing to compact."

    async def _renew_lease_until_stopped(self, *, session_id: str, owner_id: str) -> None:
        """Renew the lease each heartbeat interval until a stop is requested.

        WHAT: A renewal refused as owned elsewhere means another window now holds the session,
            so the host gives it up at once. Any other failure is logged and counted, and a
            success resets the count. ``LEASE_RENEWAL_FAILURE_LIMIT`` failures in a row give
            the session up too. Giving up starts the shutdown as its own task and returns.
        WHO: Started by ``_claim_and_start`` once the lease is held; stopped by ``_stop_heartbeat``.
        WHEN: From the claim until a stop is requested. It writes to the lease file only, never to stdout.

        Args:
            session_id (str): The session whose lease is renewed.
            owner_id (str): The owner that must still hold the lease.
        """
        consecutive_failures: int = 0
        while await self._wait_for_next_renewal():
            try:
                await self._lease_store.renew(
                    session_id=session_id,
                    owner_id=owner_id,
                    ttl_seconds=self._ttl_seconds,
                    owner_kind="desktop",
                )
            except SessionOwnedElsewhereError as error:
                log_error(msg="session host lost its lease to another window", e=error)
                self._start_lease_lost_shutdown()
                return
            except Exception as error:  # noqa: BLE001 — a failed renewal is counted, never raised
                log_error(msg="session host could not renew its lease", e=error)
                consecutive_failures += 1
                if consecutive_failures >= LEASE_RENEWAL_FAILURE_LIMIT:
                    self._start_lease_lost_shutdown()
                    return
                continue
            consecutive_failures = 0

    async def _wait_for_next_renewal(self) -> bool:
        """Wait one heartbeat interval, waking at once when a stop is requested.

        Returns:
            bool: True when the next renewal is due; False when the host is stopping.
        """
        try:
            await asyncio.wait_for(self._heartbeat_stop.wait(), timeout=self._heartbeat_seconds)
        except TimeoutError:
            return True
        return False

    def _start_lease_lost_shutdown(self) -> None:
        """Start the shutdown for a lost lease as its own task, so the heartbeat can return first.

        The shutdown awaits the heartbeat. Awaiting it from inside the heartbeat would wait on
        itself. The task is kept on the host so the event loop cannot drop it.
        """
        self._lease_lost_shutdown = asyncio.create_task(self.shutdown(reason="lease_lost"))
