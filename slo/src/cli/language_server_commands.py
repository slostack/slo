"""Hidden stdio commands used by the desktop language-server runtime."""

from __future__ import annotations

import asyncio
import math
import os
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import typer
from pydantic import BaseModel

from config.cfg import cfg
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.cli.desktop_commands import (
    DESKTOP_HELPER_ALREADY_RUNNING_EXIT_CODE,
    DESKTOP_HELPER_LOCK_UNAVAILABLE_EXIT_CODE,
)
from src.desktop.instance_lock import (
    DesktopHelperAlreadyRunningError,
    DesktopHelperInstanceLock,
    DesktopHelperLockUnavailableError,
)
from src.desktop.language_servers.catalog import LanguageServerCatalog
from src.desktop.language_servers.dao import LanguageServerId, LanguageServerLanguage
from src.desktop.language_servers.external_roots import (
    ExternalSourceConfinement,
    ExternalSourceRoots,
    ReadExternalFileMethod,
)
from src.desktop.language_servers.installer import (
    InstallFailureCode,
    InstallOutcomeDAO,
    LanguageServerInstaller,
)
from src.desktop.language_servers.locks import install_lock_path, proxy_lock_path
from src.desktop.language_servers.proxy import (
    NODE_WATCHDOG_SILENCE_SECONDS,
    LanguageServerProxy,
    ProxyFailedFrameDAO,
    ProxyFailureCode,
)
from src.desktop.language_servers.silence_watchdog import SilenceWatchdog
from src.desktop.language_servers.step_runner import SubprocessStepRunner
from src.desktop.protocol import MAX_FRAME_BYTES, DesktopRequestError
from src.desktop.workspace.session_workdir import SessionWorkdirResolver
from src.utils.json_line_stdio import FrameLineReader, FrameWriter, JsonLineTooLargeError, connect_stdin
from src.utils.worktree_path import WorktreeConfinement

_WatchdogOption = Annotated[float, typer.Option(min=0.2, hidden=True)]


def lsp_proxy(
    *,
    session: Annotated[UUID, typer.Option()],
    language: Annotated[LanguageServerLanguage, typer.Option()],
    watchdog_silence_seconds: _WatchdogOption = NODE_WATCHDOG_SILENCE_SECONDS,
) -> None:
    """Serve the language server for the session's recorded worktree."""
    _validate_watchdog(seconds=watchdog_silence_seconds)
    raise typer.Exit(
        code=asyncio.run(
            _serve_proxy(
                session_id=str(session),
                language=language,
                watchdog_silence_seconds=watchdog_silence_seconds,
            )
        )
    )


async def _serve_proxy(
    *, session_id: str, language: LanguageServerLanguage, watchdog_silence_seconds: float
) -> int:
    writer = FrameWriter.for_process_stdout(max_line_bytes=MAX_FRAME_BYTES)
    try:
        resolver = SessionWorkdirResolver(history_store=FilesystemSessionHistoryStore())
        workdir = await resolver.workdir_of(session_id=session_id)
        root = WorktreeConfinement(root=workdir).root_entry().absolute
    except DesktopRequestError as error:
        code: ProxyFailureCode = (
            "session_not_found" if error.error.code == "session_not_found" else "workspace_unavailable"
        )
        with suppress(BrokenPipeError):
            await writer.write(frame=ProxyFailedFrameDAO(code=code))
            return 1
        return 0
    slo_home = _slo_home()
    _acquire_owner_lock(lock_path=proxy_lock_path(slo_home=slo_home, worktree=root, language=language))
    catalog = LanguageServerCatalog.for_this_process()
    roots = ExternalSourceRoots(
        home=Path.home(), slo_home=slo_home, catalog=catalog, search_path=os.environ.get("PATH", "")
    ).compute(worktree=root, language=language)
    confinement = ExternalSourceConfinement(roots=roots, language=language, catalog=catalog)
    try:
        proxy = LanguageServerProxy(
            worktree=root,
            language=language,
            catalog=catalog,
            watchdog_silence_seconds=watchdog_silence_seconds,
            external_source_roots=tuple(root.real_path for root in roots),
            local_methods={"slo/readExternalFile": ReadExternalFileMethod(confinement=confinement)},
        )
        with _stop_signals(on_stop=proxy.request_stop):
            return await proxy.serve(stdin=await connect_stdin(), writer=writer)
    finally:
        confinement.close()


def lsp_install(
    *,
    server: Annotated[LanguageServerId, typer.Option()],
    watchdog_silence_seconds: _WatchdogOption = NODE_WATCHDOG_SILENCE_SECONDS,
) -> None:
    """Install the catalog's pinned language server on this node."""
    _validate_watchdog(seconds=watchdog_silence_seconds)
    slo_home = _slo_home()
    _acquire_owner_lock(lock_path=install_lock_path(slo_home=slo_home, server_id=server))
    raise typer.Exit(
        code=asyncio.run(
            _install_server(
                server_id=server,
                watchdog_silence_seconds=watchdog_silence_seconds,
            )
        )
    )


class _InstallProgressFrameDAO(BaseModel):
    frame: Literal["progress"] = "progress"
    line: str


class _InstallFinishedFrameDAO(BaseModel):
    frame: Literal["finished"] = "finished"
    outcome: Literal["succeeded", "failed"]
    message: str | None
    code: InstallFailureCode | None


class _StdioInstallReport:
    """Translate install results to the desktop's JSON-lines wire."""

    def __init__(self, *, writer: FrameWriter) -> None:
        self._writer = writer

    async def progress(self, *, line: str) -> None:
        await self._writer.write(frame=_InstallProgressFrameDAO(line=line))

    async def finish(self, *, outcome: InstallOutcomeDAO) -> None:
        if outcome.outcome != "cancelled":
            await self._writer.write(
                frame=_InstallFinishedFrameDAO(
                    outcome=outcome.outcome,
                    message=outcome.message,
                    code=outcome.failure_code,
                )
            )


async def _install_server(*, server_id: LanguageServerId, watchdog_silence_seconds: float) -> int:
    writer = FrameWriter.for_process_stdout(max_line_bytes=MAX_FRAME_BYTES)
    catalog = LanguageServerCatalog.for_this_process()
    runner = SubprocessStepRunner(cwd=catalog.install_dir(server_id=server_id).parent)
    cancelled = asyncio.Event()

    def expire() -> None:
        runner.kill_current_group_now()
        os._exit(1)

    watchdog = SilenceWatchdog(silence_seconds=watchdog_silence_seconds, on_silence=expire)
    with _stop_signals(on_stop=cancelled.set):
        stdin = await connect_stdin()
        watchdog.start()
        reader = asyncio.create_task(
            _watch_install_input(stdin=stdin, watchdog=watchdog, cancelled=cancelled)
        )
        try:
            outcome = await LanguageServerInstaller(catalog=catalog, runner=runner).install(
                server_id=server_id,
                report=_StdioInstallReport(writer=writer),
                cancelled=cancelled,
            )
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
    return 0 if outcome.outcome == "succeeded" else 1


async def _watch_install_input(
    *,
    stdin: asyncio.StreamReader,
    watchdog: SilenceWatchdog,
    cancelled: asyncio.Event,
) -> None:
    lines = FrameLineReader(reader=stdin, max_line_bytes=MAX_FRAME_BYTES)
    while True:
        try:
            line = await lines.next_line()
        except JsonLineTooLargeError:
            continue
        except OSError:
            line = None
        if line is None:
            cancelled.set()
            return
        watchdog.frame_received()


def _validate_watchdog(*, seconds: float) -> None:
    if not math.isfinite(seconds):
        raise typer.BadParameter("Must be finite.", param_hint="--watchdog-silence-seconds")


def _slo_home() -> Path:
    return Path(cfg(key="SLO_HOME") or Path.home() / ".slo")


def _acquire_owner_lock(*, lock_path: Path) -> None:
    """Hold the non-inheritable lock until process exit, not just until serving returns."""
    try:
        DesktopHelperInstanceLock.acquire(lock_path=lock_path)
    except DesktopHelperAlreadyRunningError as error:
        typer.echo(message="Another language-server owner is running.", err=True)
        raise typer.Exit(code=DESKTOP_HELPER_ALREADY_RUNNING_EXIT_CODE) from error
    except DesktopHelperLockUnavailableError as error:
        typer.echo(message="Cannot take the language-server owner lock.", err=True)
        raise typer.Exit(code=DESKTOP_HELPER_LOCK_UNAVAILABLE_EXIT_CODE) from error


@contextmanager
def _stop_signals(*, on_stop: Callable[[], None]) -> Iterator[None]:
    """Route TERM and HUP through the owner's EOF cleanup."""
    loop = asyncio.get_running_loop()
    signals = (signal.SIGTERM, signal.SIGHUP)
    for stop_signal in signals:
        loop.add_signal_handler(stop_signal, on_stop)
    try:
        yield
    finally:
        for stop_signal in signals:
            loop.remove_signal_handler(stop_signal)
