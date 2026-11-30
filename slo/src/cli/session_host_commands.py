"""Typer sub-app ``slo session-host``: serves one Slo session with no screen (113.a.2.4 §7.3).

Hidden from ``slo --help``: the desktop starts one host per session it runs, people do not.
The host is ``src/agents/slo_agent/session_host/host.py``. This module only wires stdio,
SIGTERM and the exit code.
"""

from __future__ import annotations

import asyncio
import os
import signal
from functools import partial
from pathlib import Path
from typing import Optional

import typer

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.session_host.host import SessionHost
from src.agents.slo_agent.session_host.protocol import (
    HostFailedFrameDAO,
    HostFrameWriter,
    HostOwnedElsewhereFrameDAO,
    HostReadyFrameDAO,
    SessionHostStartOutcome,
)
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.cli.session_config import InteractiveSessionConfig
from src.utils.json_line_stdio import connect_stdin

__all__ = [
    "EXIT_FAILED",
    "EXIT_OWNED_ELSEWHERE",
    "EXIT_STOPPED",
    "build_host_session_config",
    "enter_project_folder",
    "run_default_session_host",
    "run_session_host",
    "session_host_app",
]

EXIT_STOPPED: int = 0
"""The session started and then stopped: shutdown, end of stdin, SIGTERM or a lost lease."""

EXIT_FAILED: int = 1
"""The session could not start."""

EXIT_OWNED_ELSEWHERE: int = 3
"""Another Slo window owns the session, so this host did not start."""


session_host_app: typer.Typer = typer.Typer(
    name="session-host",
    help="Serve one Slo session with no screen.",
    add_completion=False,
    no_args_is_help=False,
)


@session_host_app.callback(invoke_without_command=True)
def _serve_session_host(
    workdir: Path = typer.Option(..., "--workdir", help="Project folder the session runs in."),
    resume: Optional[str] = typer.Option(None, "--resume", help="Session id or name to resume."),
) -> None:
    """Serve the session until it stops; the exit code is the host's."""
    raise typer.Exit(code=asyncio.run(run_default_session_host(workdir=workdir, resume_session_id=resume)))


async def build_host_session_config(*, workdir: Path, resume_session_id: Optional[str]) -> SessionConfigDAO:
    """Build a host session's config exactly as the TUI builds its own, inside the running loop.

    The TUI reads the resumed session's saved model with the sync
    ``InteractiveSessionConfig.resolve_resumed_model_name`` on its boot path. The host is already
    inside the event loop, so it awaits the async read instead.

    Args:
        workdir (Path): Project folder the session runs in.
        resume_session_id (Optional[str]): Canonical id of the session to resume, or ``None``.

    Returns:
        SessionConfigDAO: The config the session is built from.
    """
    resumed_model_name: Optional[str] = await InteractiveSessionConfig.read_resumed_model_name(
        session_id=resume_session_id
    )
    return InteractiveSessionConfig.build(
        workdir=workdir,
        resume_session_id=resume_session_id,
        resumed_model_name=resumed_model_name,
    )


async def run_default_session_host(*, workdir: Path, resume_session_id: Optional[str]) -> int:
    """Build the host over the default history root and serve this process's stdio.

    The stdout reservation happens first, so nothing that runs afterwards can write a line
    that is not a frame to the protocol descriptor.

    Args:
        workdir (Path): Project folder the session runs in.
        resume_session_id (Optional[str]): Session id or name to resume, or ``None``.

    Returns:
        int: The host's exit code: 0 stopped, 1 failed, 3 owned elsewhere.
    """
    frame_writer: HostFrameWriter = HostFrameWriter.for_process_stdout()
    enter_project_folder(workdir=workdir)
    host: SessionHost = SessionHost(
        workdir=workdir,
        resume_session_id=resume_session_id,
        lease_store=SessionOwnershipLeaseStore(history_root=FilesystemSessionHistoryStore().root),
        config_builder=build_host_session_config,
        frame_writer=frame_writer,
    )
    return await run_session_host(host=host, reader=await connect_stdin())


def enter_project_folder(*, workdir: Path) -> None:
    """Make ``workdir`` this process's folder, because the agent's tools run in the process folder.

    The desktop starts the host from its own folder, as it starts the helper, so a folder-sensitive
    ``slo`` (a pyenv shim reading ``.python-version``) resolves to the same Slo for both. A missing
    folder is left for ``SessionHost.start`` to report as ``workdir_invalid``.

    Args:
        workdir (Path): Project folder the session runs in.
    """
    if workdir.is_dir():
        os.chdir(workdir)


async def run_session_host(*, host: SessionHost, reader: asyncio.StreamReader) -> int:
    """Start the host and, when it is ready, serve it until it stops.

    Args:
        host (SessionHost): The host to start and serve.
        reader (asyncio.StreamReader): Stream connected to the host's stdin.

    Returns:
        int: The exit code for the outcome: 0 after a stop, 1 when the start failed, 3 when
            another window owns the session.
    """
    outcome: SessionHostStartOutcome = await host.start()
    match outcome:
        case HostReadyFrameDAO():
            return await _serve_until_stopped(host=host, reader=reader)
        case HostOwnedElsewhereFrameDAO():
            return EXIT_OWNED_ELSEWHERE
        case HostFailedFrameDAO():
            return EXIT_FAILED


async def _serve_until_stopped(*, host: SessionHost, reader: asyncio.StreamReader) -> int:
    """Serve a ready host, with SIGTERM starting its shutdown, until it stops.

    SIGTERM is installed only once the host is ready. Before that the default action
    applies, and the lease expires on its own after its time-to-live.

    Args:
        host (SessionHost): A host that has reported ``ready``.
        reader (asyncio.StreamReader): Stream connected to the host's stdin.

    Returns:
        int: ``EXIT_STOPPED``.
    """
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    shutdown_tasks: set[asyncio.Task[None]] = set()
    loop.add_signal_handler(
        signal.SIGTERM,
        partial(_shut_down_on_sigterm, host=host, shutdown_tasks=shutdown_tasks),
    )
    try:
        await host.serve_until_shutdown(reader=reader)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
    return EXIT_STOPPED


def _shut_down_on_sigterm(*, host: SessionHost, shutdown_tasks: set[asyncio.Task[None]]) -> None:
    """Start the host's shutdown from the SIGTERM handler and keep its task alive until it ends.

    Args:
        host (SessionHost): The host to stop with reason ``signal``.
        shutdown_tasks (set[asyncio.Task[None]]): Holds the shutdown task so the loop cannot drop it.
    """
    task: asyncio.Task[None] = asyncio.ensure_future(host.shutdown(reason="signal"))
    shutdown_tasks.add(task)
    task.add_done_callback(shutdown_tasks.discard)
