"""Static-token MCP servers through the real adapter, service and a real local MCP server (spec 121, 9.1)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.connectors.dao import ConnectorAuthMethod, ConnectRequestDAO
from src.connectors.errors import ConnectorAuthError, ConnectorScopeError, ConnectorSecurityError
from src.connectors.mcp.adapter import McpBindingConfigDAO
from src.connectors.mcp.server_service import McpProvidedTokenCallbacks
from src.connectors.registry import GENERIC_MCP_ADAPTER_REF
from src.connectors.service import ConnectorService
from tests.connectors._mcp_conformance_server import McpConformanceServer

_TOKEN: str = "token-for-api-token-tests"
_TABLES: tuple[str, ...] = (
    "provider_connections",
    "provider_credentials",
    "connector_bindings",
    "action_policies",
    "action_audit_log",
)


def _token_request(*, url: str) -> ConnectRequestDAO:
    """Build the request a token ``add`` sends."""
    binding_config: McpBindingConfigDAO = McpBindingConfigDAO.for_http_server(
        connector_id="token_server", display_name="token-server", url=url, auth_mode="api_token"
    )
    return ConnectRequestDAO(
        connector_id="token_server",
        adapter_reference=GENERIC_MCP_ADAPTER_REF,
        auth_method=ConnectorAuthMethod.API_TOKEN,
        config=binding_config.model_dump(mode="json"),
    )


def _row_counts(*, connectors_dir: Path) -> dict[str, int]:
    """Count every table's rows; empty when the database was never created."""
    database_path: Path = connectors_dir / "connectors.db"
    if not database_path.exists():
        return {}
    with sqlite3.connect(database_path) as database:
        return {
            table: database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in _TABLES
        }


async def test_connect_lists_tools_with_bearer_header_when_api_token_is_accepted(tmp_path: Path) -> None:
    """The server sees the Bearer header on tools/list and the token is stored as access_token."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer(required_bearer_token=_TOKEN) as conformance_server:
        try:
            status = await service.connect(
                request=_token_request(url=conformance_server.url),
                callbacks=McpProvidedTokenCallbacks(token=_TOKEN),
            )
        finally:
            await service.close()
        assert conformance_server.observed_list_authorization == [f"Bearer {_TOKEN}"]
    assert status.status == "connected"
    assert status.auth_method is ConnectorAuthMethod.API_TOKEN
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        assert database.execute("SELECT access_token FROM provider_credentials").fetchall() == [(_TOKEN,)]


@pytest.mark.parametrize("rejection_status", [401, 403])
async def test_connect_raises_api_token_rejected_and_persists_nothing_when_server_answers_401_or_403(
    tmp_path: Path, rejection_status: int
) -> None:
    """A 401 or a plain 403 to the token becomes mcp_api_token_rejected and nothing is written."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer(required_bearer_token="some-other-token") as conformance_server:
        conformance_server.rejection_status = rejection_status
        try:
            with pytest.raises(ConnectorAuthError) as raised:
                await service.connect(
                    request=_token_request(url=conformance_server.url),
                    callbacks=McpProvidedTokenCallbacks(token=_TOKEN),
                )
        finally:
            await service.close()
    assert raised.value.error_code == "mcp_api_token_rejected"
    assert set(_row_counts(connectors_dir=connectors_dir).values()) <= {0}


async def test_connect_keeps_insufficient_scope_error_when_token_server_answers_scope_403(
    tmp_path: Path,
) -> None:
    """A 403 carrying insufficient_scope is a scope error, not a rejected token."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer() as conformance_server:
        conformance_server.refuse_posts_with = (403, b'Bearer error="insufficient_scope"')
        try:
            with pytest.raises(ConnectorScopeError) as raised:
                await service.connect(
                    request=_token_request(url=conformance_server.url),
                    callbacks=McpProvidedTokenCallbacks(token=_TOKEN),
                )
        finally:
            await service.close()
    assert raised.value.error_code == "mcp_http_insufficient_scope"
    assert set(_row_counts(connectors_dir=connectors_dir).values()) <= {0}


async def test_connect_rejects_token_shorter_than_six_characters_before_any_request(tmp_path: Path) -> None:
    """A 5-character token fails with mcp_api_token_invalid and the server sees no request."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer(required_bearer_token="abcde") as conformance_server:
        try:
            with pytest.raises(ConnectorSecurityError) as raised:
                await service.connect(
                    request=_token_request(url=conformance_server.url),
                    callbacks=McpProvidedTokenCallbacks(token="abcde"),
                )
        finally:
            await service.close()
        assert conformance_server.list_tools_count == 0
    assert raised.value.error_code == "mcp_api_token_invalid"
    assert set(_row_counts(connectors_dir=connectors_dir).values()) <= {0}


async def test_error_text_never_contains_token_when_server_rejects_it(tmp_path: Path) -> None:
    """The rejection error carries only its code, with no token and no chained cause."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer(required_bearer_token="some-other-token") as conformance_server:
        try:
            with pytest.raises(ConnectorAuthError) as raised:
                await service.connect(
                    request=_token_request(url=conformance_server.url),
                    callbacks=McpProvidedTokenCallbacks(token=_TOKEN),
                )
        finally:
            await service.close()
    assert _TOKEN not in str(raised.value)
    assert _TOKEN not in repr(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True
