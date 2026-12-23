"""Open (auth_mode none) MCP servers over HTTP through the real service and a real local MCP server."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.connectors.dao import ConnectorAuthMethod, ConnectRequestDAO
from src.connectors.errors import ConnectorReauthRequiredError, ConnectorSecurityError
from src.connectors.mcp.adapter import McpBindingConfigDAO
from src.connectors.mcp.client import McpServerConfigDAO
from src.connectors.mcp.server_service import McpNoPromptCallbacks
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.registry import GENERIC_MCP_ADAPTER_REF
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService
from tests.connectors._mcp_conformance_server import McpConformanceServer


def _open_request(
    *,
    url: str,
    accepted_scope_sets_by_action: dict[str, tuple[tuple[str, ...], ...]] | None = None,
) -> ConnectRequestDAO:
    """Build the request an unauthenticated probe sends for an HTTP server."""
    binding_config: McpBindingConfigDAO = McpBindingConfigDAO.for_http_server(
        connector_id="open_server",
        display_name="open-server",
        url=url,
        auth_mode="none",
        read_only_upstream_tools=("sample-read-item",),
        accepted_scope_sets_by_action=accepted_scope_sets_by_action,
    )
    return ConnectRequestDAO(
        connector_id="open_server",
        adapter_reference=GENERIC_MCP_ADAPTER_REF,
        auth_method=ConnectorAuthMethod.NONE,
        config=binding_config.model_dump(mode="json"),
    )


def _count_rows(*, connectors_dir: Path) -> dict[str, int]:
    """Count rows of the three tables a connect could write; empty when no database exists."""
    database_path: Path = connectors_dir / "connectors.db"
    if not database_path.exists():
        return {}
    with sqlite3.connect(database_path) as database:
        return {
            table: database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in ("provider_connections", "provider_credentials", "connector_bindings")
        }


async def test_connect_lists_tools_without_authorization_header_when_http_auth_is_none(
    tmp_path: Path,
) -> None:
    """An open server is connected with auth_method none, an empty credential and no Authorization header."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer() as conformance_server:
        try:
            status = await service.connect(
                request=_open_request(url=conformance_server.url), callbacks=McpNoPromptCallbacks()
            )
        finally:
            await service.close()

        assert conformance_server.list_tools_count >= 1
        assert set(conformance_server.observed_list_authorization) == {""}
    assert status.status == "connected"
    assert status.auth_method is ConnectorAuthMethod.NONE
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        assert database.execute(
            "SELECT auth_method, status, last_error_code FROM provider_connections"
        ).fetchall() == [("none", "connected", None)]
        assert database.execute(
            "SELECT access_token, refresh_token, token_type, session_key, extra_secrets_json "
            "FROM provider_credentials"
        ).fetchall() == [(None, None, None, None, "{}")]
        (cached_actions_json,) = database.execute(
            "SELECT cached_actions_json FROM connector_bindings"
        ).fetchone()
    assert "sample_read_item" in cached_actions_json


async def test_open_server_executes_read_action_without_credential_when_connected(tmp_path: Path) -> None:
    """A fresh service runs a cached read action against an open server with no Authorization header."""
    connectors_dir: Path = tmp_path / "connectors"
    async with McpConformanceServer() as conformance_server:
        connect_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            await connect_service.connect(
                request=_open_request(url=conformance_server.url), callbacks=McpNoPromptCallbacks()
            )
        finally:
            await connect_service.close()

        fresh_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            result = await fresh_service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="open_server",
                    action_id="sample_read_item",
                    tool_call_id="call-open-read",
                    arguments={"item_id": "item-3"},
                ),
                gate_holder=ConfirmationGateHolder(),
            )
        finally:
            await fresh_service.close()

        assert result.write_outcome == "succeeded"
        assert result.data["item_id"] == "item-3"
        assert conformance_server.observed_authorization == [""]


async def test_open_server_action_is_not_denied_by_scope_when_scope_sets_are_declared(
    tmp_path: Path,
) -> None:
    """An auth-none connection has no scopes, yet declared scope sets must not block its tools."""
    connectors_dir: Path = tmp_path / "connectors"
    async with McpConformanceServer() as conformance_server:
        connect_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            await connect_service.connect(
                request=_open_request(
                    url=conformance_server.url,
                    accepted_scope_sets_by_action={"sample_read_item": (("items.read",),)},
                ),
                callbacks=McpNoPromptCallbacks(),
            )
        finally:
            await connect_service.close()

        fresh_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            result = await fresh_service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="open_server",
                    action_id="sample_read_item",
                    tool_call_id="call-open-scoped-read",
                    arguments={"item_id": "item-4"},
                ),
                gate_holder=ConfirmationGateHolder(),
            )
        finally:
            await fresh_service.close()

    assert result.data["item_id"] == "item-4"


async def test_connect_raises_reauth_required_and_persists_nothing_when_server_is_protected(
    tmp_path: Path,
) -> None:
    """A server that answers 401 to the unauthenticated listing is not saved by connect."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer(oauth=True) as conformance_server:
        try:
            with pytest.raises(ConnectorReauthRequiredError) as error:
                await service.connect(
                    request=_open_request(url=conformance_server.url), callbacks=McpNoPromptCallbacks()
                )
        finally:
            await service.close()

    assert error.value.error_code == "mcp_http_401"
    assert set(_count_rows(connectors_dir=connectors_dir).values()) <= {0}


async def test_connect_with_auth_none_is_rejected_when_transport_is_stdio(tmp_path: Path) -> None:
    """Unauthenticated stdio stays closed: it is rejected before any process is spawned or row written."""
    connectors_dir: Path = tmp_path / "connectors"
    stdio_config: McpBindingConfigDAO = McpBindingConfigDAO(
        connector_id="stdio_server",
        display_name="stdio-server",
        server=McpServerConfigDAO(transport_mode="mcp_stdio", command="slo-never-spawned-command"),
        auth_mode="none",
    )
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        with pytest.raises(ConnectorSecurityError) as error:
            await service.connect(
                request=ConnectRequestDAO(
                    connector_id="stdio_server",
                    adapter_reference=GENERIC_MCP_ADAPTER_REF,
                    auth_method=ConnectorAuthMethod.NONE,
                    config=stdio_config.model_dump(mode="json"),
                ),
                callbacks=McpNoPromptCallbacks(),
            )
    finally:
        await service.close()

    assert error.value.error_code == "mcp_unauthenticated_model_contract_pending"
    assert set(_count_rows(connectors_dir=connectors_dir).values()) <= {0}
