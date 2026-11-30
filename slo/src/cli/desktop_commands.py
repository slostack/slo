"""Typer sub-app ``slo desktop-helper``: serves the Slo desktop app over stdin and stdout (113.a.2.1 §6.4).

Hidden from ``slo --help``: the Electron app starts it, people do not. This module builds
the real collaborators at the default paths under ``SLO_HOME``; the router is
``src/desktop/helper.py``.
"""

from __future__ import annotations

import asyncio
import getpass
import socket

import typer

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from src.desktop.auth.service import DesktopAuthenticationService
from src.desktop.helper import DesktopHelper
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.prompts.sender import DesktopPromptSender
from src.desktop.protocol import MAX_FRAME_BYTES
from src.desktop.sessions.finder import LiveSessionFinder
from src.desktop.settings.catalog import DesktopModelCatalog
from src.desktop.settings.sender import DesktopSettingsSender
from src.utils.json_line_stdio import FrameWriter, connect_stdin

__all__ = ["desktop_app", "run_default_helper"]


desktop_app: typer.Typer = typer.Typer(
    name="desktop-helper",
    help="Serve the Slo desktop app over stdin and stdout.",
    add_completion=False,
    no_args_is_help=False,
)


@desktop_app.callback(invoke_without_command=True)
def _serve_desktop_helper() -> None:
    """Serve requests until stdin closes; the exit code is the helper's."""
    raise typer.Exit(code=asyncio.run(run_default_helper()))


async def run_default_helper(*, finder_class: type[LiveSessionFinder] = LiveSessionFinder) -> int:
    """Build the helper over the default stores and serve this process's stdin and stdout.

    The stdout reservation happens first, so nothing that runs afterwards can write a
    non-frame line to the protocol descriptor.

    Args:
        finder_class (type[LiveSessionFinder], optional): Finder implementation to compose.
            Defaults to LiveSessionFinder; tests pass a subclass to prove stdout isolation.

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
        finder=finder,
        reader=history_reader,
        gateway=gateway,
        prompts=prompts,
        settings=settings,
        models=model_catalog,
        authentication=DesktopAuthenticationService.create_default(),
    )
    return await helper.serve(reader=await connect_stdin(), writer=writer)
