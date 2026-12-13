"""Typer sub-app ``slo desktop-helper``: serves the Slo desktop app over stdin and stdout (113.a.2.1 §6.4).

Hidden from ``slo --help``: the Electron app starts it, people do not. This module builds
the real collaborators at the default paths under ``SLO_HOME``; the router is
``src/desktop/helper.py``. Only one helper per OS user runs: the callback takes the instance
lock before anything else and keeps it until the process is gone (113.a.2.11 §3).
"""

from __future__ import annotations

import asyncio
import getpass
import socket
from pathlib import Path

import typer

from config.cfg import cfg
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from src.desktop.auth.service import DesktopAuthenticationService
from src.desktop.helper import DesktopHelper
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.instance_lock import (
    DesktopHelperAlreadyRunningError,
    DesktopHelperInstanceLock,
    DesktopHelperLockUnavailableError,
)
from src.desktop.project_folders.service import ProjectFolderService
from src.desktop.prompts.sender import DesktopPromptSender
from src.desktop.protocol import MAX_FRAME_BYTES
from src.desktop.sessions.deleter import SessionDeleter
from src.desktop.sessions.finder import LiveSessionFinder
from src.desktop.settings.catalog import DesktopModelCatalog
from src.desktop.settings.sender import DesktopSettingsSender
from src.desktop.workspace.service import WorkspaceFileService
from src.desktop.workspace.session_workdir import SessionWorkdirResolver
from src.utils.json_line_stdio import FrameWriter, connect_stdin

__all__ = [
    "DESKTOP_HELPER_ALREADY_RUNNING_EXIT_CODE",
    "DESKTOP_HELPER_LOCK_UNAVAILABLE_EXIT_CODE",
    "default_desktop_helper_lock_path",
    "desktop_app",
    "run_default_helper",
]

DESKTOP_HELPER_ALREADY_RUNNING_EXIT_CODE: int = 75
"""Exit status of a helper refused because another desktop helper of this OS user holds the lock.

75 is ``EX_TEMPFAIL`` from sysexits.h: the refusal is temporary, the holder is still running."""

DESKTOP_HELPER_LOCK_UNAVAILABLE_EXIT_CODE: int = 73
"""Exit status of a helper that could not create or lock the lock file, so it refused to serve.

73 is ``EX_CANTCREAT`` from sysexits.h. It differs from 75 on purpose: no other helper is known to
be running, the lock itself is broken (permissions, a file where ``run`` belongs, a full disk)."""


desktop_app: typer.Typer = typer.Typer(
    name="desktop-helper",
    help="Serve the Slo desktop app over stdin and stdout.",
    add_completion=False,
    no_args_is_help=False,
)


@desktop_app.callback(invoke_without_command=True)
def _serve_desktop_helper() -> None:
    """Serve requests until stdin closes, but only while no other desktop helper of this OS user runs.

    WHO: the Electron app starts it over stdio, locally or over SSH on a node.
    WHEN: the instance lock is taken first, before any store, session or stdout reservation exists.
    A refused helper writes one stderr line, writes nothing to stdout and exits 75. A helper that
    cannot create or lock the lock file fails closed the same way with exit 73: without the lock
    the one-helper rule cannot be enforced, so it does not serve.

    LIFETIME: the lock is never released here. The kernel frees it when this process is gone, so a
    process that stays alive after its serve loop returned (an unjoined thread, a slow shutdown)
    still occupies the slot and no second helper can start beside it.

    Raises:
        typer.Exit: With the helper's exit code, 75 when another helper holds the lock, or 73 when
            the lock file is unavailable.
    """
    try:
        DesktopHelperInstanceLock.acquire(lock_path=default_desktop_helper_lock_path())
    except DesktopHelperAlreadyRunningError as refusal:
        typer.echo(message=f"slo desktop-helper: {refusal}", err=True)
        raise typer.Exit(code=DESKTOP_HELPER_ALREADY_RUNNING_EXIT_CODE) from refusal
    except DesktopHelperLockUnavailableError as unavailable:
        typer.echo(message=f"slo desktop-helper: {unavailable}", err=True)
        raise typer.Exit(code=DESKTOP_HELPER_LOCK_UNAVAILABLE_EXIT_CODE) from unavailable
    raise typer.Exit(code=asyncio.run(run_default_helper()))


def default_desktop_helper_lock_path() -> Path:
    """Return the instance lock file under the current Slo home.

    The home is read at call time through ``cfg``, so the lock moves with the other state when
    ``SLO_HOME`` is set. Same resolution as ``ChannelGateway.default_channels_dir``.

    Returns:
        Path: ``<slo home>/run/desktop-helper.lock``; its ``run`` directory may not exist yet.
    """
    slo_home: Path = Path(str(cfg(key="SLO_HOME") or Path.home() / ".slo"))
    return slo_home / "run" / "desktop-helper.lock"


async def run_default_helper(
    *,
    finder_class: type[LiveSessionFinder] = LiveSessionFinder,
    project_folders: ProjectFolderService | None = None,
    session_deleter: SessionDeleter | None = None,
) -> int:
    """Build the helper over the default stores and serve this process's stdin and stdout.

    The stdout reservation happens first, so nothing that runs afterwards can write a
    non-frame line to the protocol descriptor.

    Args:
        finder_class (type[LiveSessionFinder], optional): Finder implementation to compose.
            Defaults to LiveSessionFinder; tests pass a subclass to prove stdout isolation.
        project_folders (ProjectFolderService | None, optional): Folder service to serve.
            Defaults to the default-desktop-home service the helper composes.
        session_deleter (SessionDeleter | None, optional): Deleter to serve. Defaults to a
            deleter over this process's finder and history store.

    Returns:
        int: 0 when stdin closes.
    """
    writer: FrameWriter = FrameWriter.for_process_stdout(max_line_bytes=MAX_FRAME_BYTES)
    gateway: ChannelGateway = await ChannelGateway.default()
    history_store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore()
    history_reader: SessionHistoryReader = SessionHistoryReader(history_store=history_store)
    finder: LiveSessionFinder = finder_class(
        lease_store=SessionOwnershipLeaseStore(history_root=history_store.root),
        gateway=gateway,
        history_store=history_store,
        history_reader=history_reader,
    )
    prompts: DesktopPromptSender = await DesktopPromptSender.create(
        gateway=gateway,
        finder=finder,
        host_name=socket.gethostname(),
        os_user=getpass.getuser(),
    )
    model_catalog: DesktopModelCatalog = DesktopModelCatalog()
    settings: DesktopSettingsSender = await DesktopSettingsSender.create(
        gateway=gateway,
        finder=finder,
        history_store=history_store,
        catalog=model_catalog,
        host_name=socket.gethostname(),
        os_user=getpass.getuser(),
    )
    helper: DesktopHelper = DesktopHelper(
        project_folders=project_folders,
        finder=finder,
        reader=history_reader,
        gateway=gateway,
        prompts=prompts,
        settings=settings,
        models=model_catalog,
        authentication=DesktopAuthenticationService.create_default(),
        workspace=WorkspaceFileService(workdirs=SessionWorkdirResolver(history_store=history_store)),
        session_deleter=session_deleter,
        history_store=history_store,
    )
    return await helper.serve(reader=await connect_stdin(), writer=writer)
