"""``McpServerService.add`` against a server that never answers (spec 121, AC-33)."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from src.connectors.mcp.server_service import McpServerService
from src.connectors.service import ConnectorService

_TABLES: tuple[str, ...] = (
    "provider_connections",
    "provider_credentials",
    "connector_bindings",
    "action_policies",
    "action_audit_log",
)


async def test_add_saves_nothing_when_probe_is_cancelled_mid_request(tmp_path: Path) -> None:
    """A raw TCP server accepts and stays silent; cancelling the add leaves all five tables empty."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    accepted: asyncio.Event = asyncio.Event()
    open_writers: list[asyncio.StreamWriter] = []

    async def accept_and_stay_silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Accept one connection, signal the test, and never answer."""
        open_writers.append(writer)
        accepted.set()
        await asyncio.sleep(60)

    tcp_server: asyncio.Server = await asyncio.start_server(accept_and_stay_silent, host="127.0.0.1", port=0)
    port: int = tcp_server.sockets[0].getsockname()[1]
    add_task: asyncio.Task = asyncio.create_task(
        McpServerService(connector_service=service).add(
            name="silent", transport="http", url=f"http://127.0.0.1:{port}/mcp/"
        )
    )
    try:
        async with asyncio.timeout(10):
            await accepted.wait()
        add_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await add_task
    finally:
        await service.close()
        for writer in open_writers:
            writer.close()
        tcp_server.close()
        await tcp_server.wait_closed()

    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        counts: dict[str, int] = {
            table: database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in _TABLES
        }
    assert counts == {table: 0 for table in _TABLES}
