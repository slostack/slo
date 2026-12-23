"""Service journeys for pending bindings, inspection and reset (spec 121, slice 2).

Real ``ConnectorService``, real repository and real SQLite files under ``tmp_path``. The only
third party is the local MCP conformance server, used to sign a server in before ``reset``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

import pytest

from src.connectors.dao import (
    ActionPolicyMode,
    BindingInspectionDAO,
    ConnectionStatusDAO,
    ConnectorAuthMethod,
    ConnectRequestDAO,
)
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorNotConnectedError,
)
from src.connectors.mcp.adapter import McpBindingConfigDAO
from src.connectors.registry import GENERIC_MCP_ADAPTER_REF
from src.connectors.service import ConnectorService
from tests.connectors._mcp_conformance_server import McpConformanceServer

_STORED_TOKEN: str = "pending-journey-token-7431"


class _ScriptedTokenCallbacks:
    """Answer the single hidden-token prompt of an api_token connect without a terminal."""

    async def present_authorization(self, *, presentation: object, is_graphical_host: bool) -> None:
        """Reject browser authorization because api_token never opens one."""
        raise AssertionError("api_token connect must not present an authorization URL")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Return the scripted token."""
        return _STORED_TOKEN

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Reject visible prompts."""
        raise AssertionError("api_token connect must not request visible text")

    async def wait_for_manual_response(self) -> str:
        """Reject manual redirects."""
        raise AssertionError("api_token connect has no manual redirect")


def _pending_request(
    *,
    connector_id: str,
    auth_method: Optional[ConnectorAuthMethod] = ConnectorAuthMethod.OAUTH_MCP,
    url: str = "https://example.test/mcp",
    auth_mode: str = "oauth_mcp",
) -> ConnectRequestDAO:
    """Build the request ``add`` would send for a protected server, with no network involved."""
    binding_config: McpBindingConfigDAO = McpBindingConfigDAO.for_http_server(
        connector_id=connector_id,
        display_name=connector_id,
        url=url,
        auth_mode=auth_mode,  # type: ignore[arg-type]
        read_only_upstream_tools=("sample-read-item",),
    )
    return ConnectRequestDAO(
        connector_id=connector_id,
        adapter_reference=GENERIC_MCP_ADAPTER_REF,
        auth_method=auth_method,
        config=binding_config.model_dump(mode="json"),
    )


def _read_rows(*, connectors_dir: Path, sql: str) -> list[tuple]:
    """Read raw rows from the real database file."""
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        return database.execute(sql).fetchall()


def _all_connection_and_binding_rows(*, connectors_dir: Path) -> list[tuple]:
    """Read every stored connection, credential and binding row, to prove a read changed nothing."""
    return _read_rows(
        connectors_dir=connectors_dir,
        sql="SELECT c.*, k.*, b.* FROM provider_connections AS c "
        "JOIN provider_credentials AS k USING (connection_id) "
        "JOIN connector_bindings AS b USING (connection_id) ORDER BY b.connector_id",
    )


async def _sign_in_token_server(*, service: ConnectorService, connector_id: str, url: str) -> None:
    """Sign a server in with a static token against the local open conformance server."""
    await service.connect(
        request=_pending_request(
            connector_id=connector_id,
            auth_method=ConnectorAuthMethod.API_TOKEN,
            url=url,
            auth_mode="api_token",
        ),
        callbacks=_ScriptedTokenCallbacks(),
    )


async def test_register_saves_pending_binding_with_empty_credential_when_called_without_network(
    tmp_path: Path,
) -> None:
    """A pending server is stored as needs_login with an empty credential and no tools."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        status: ConnectionStatusDAO = await service.register_pending_binding(
            request=_pending_request(connector_id="my_server")
        )
    finally:
        await service.close()

    assert status.status == "needs_login"
    assert status.connector_id == "my_server"
    connection_rows = _read_rows(
        connectors_dir=connectors_dir,
        sql="SELECT provider_key, account_label, auth_method, status, last_error_code, "
        "granted_scopes_json, security_version, credential_version FROM provider_connections",
    )
    assert connection_rows == [("my_server", "my_server", "oauth_mcp", "needs_login", None, "[]", 1, 1)]
    credential_rows = _read_rows(
        connectors_dir=connectors_dir,
        sql="SELECT access_token, refresh_token, token_type, session_key, extra_secrets_json, "
        "credential_version FROM provider_credentials",
    )
    assert credential_rows == [(None, None, None, None, "{}", 1)]
    binding_rows = _read_rows(
        connectors_dir=connectors_dir,
        sql="SELECT connector_id, transport_mode, adapter_ref, enabled, cached_actions_json, "
        "security_version FROM connector_bindings",
    )
    assert binding_rows == [("my_server", "mcp_http", GENERIC_MCP_ADAPTER_REF, 1, "[]", 1)]


@pytest.mark.parametrize(
    ("connector_id", "auth_method"),
    (
        ("my_server", None),
        ("my_server", ConnectorAuthMethod.OAUTH_PKCE),
        # Gmail's built-in descriptor supports oauth_pkce; the requested generic MCP adapter does not.
        # The auth-method check runs first and uses the requested adapter (spec 121 section 9.0.3).
        ("gmail", ConnectorAuthMethod.OAUTH_PKCE),
    ),
)
async def test_register_rejects_auth_method_when_it_is_missing_or_unsupported(
    tmp_path: Path, connector_id: str, auth_method: Optional[ConnectorAuthMethod]
) -> None:
    """The auth method must be set and listed by the requested adapter, checked before the reserved id."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        with pytest.raises(ConnectorConfigError) as error:
            await service.register_pending_binding(
                request=_pending_request(connector_id=connector_id, auth_method=auth_method)
            )
    finally:
        await service.close()

    assert error.value.error_code == "unsupported_auth_method"
    assert not (connectors_dir / "connectors.db").exists()


@pytest.mark.parametrize("reserved_id", ("gmail", "google", "telegram"))
async def test_register_rejects_id_when_it_is_a_builtin_connector_or_provider_key(
    tmp_path: Path, reserved_id: str
) -> None:
    """Built-in connector ids and provider keys can never name an MCP server."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        with pytest.raises(ConnectorConfigError) as error:
            await service.register_pending_binding(request=_pending_request(connector_id=reserved_id))
    finally:
        await service.close()

    assert error.value.error_code == "connector_id_reserved"
    assert not (connectors_dir / "connectors.db").exists()


async def test_register_rejects_id_when_already_bound(tmp_path: Path) -> None:
    """A second registration of one id fails and leaves the first row alone."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        await service.register_pending_binding(request=_pending_request(connector_id="my_server"))
        with pytest.raises(ConnectorConfigError) as register_error:
            await service.register_pending_binding(request=_pending_request(connector_id="my_server"))
        with pytest.raises(ConnectorConfigError) as available_error:
            await service.ensure_connector_id_available(connector_id="my_server")
    finally:
        await service.close()

    assert register_error.value.error_code == "connector_already_registered"
    assert available_error.value.error_code == "connector_already_registered"
    assert _read_rows(connectors_dir=connectors_dir, sql="SELECT COUNT(*) FROM connector_bindings") == [(1,)]


async def test_ensure_connector_id_available_reads_without_creating_database_when_nothing_is_saved(
    tmp_path: Path,
) -> None:
    """The pre-probe check is read only: no directory, no database, no upgrade."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        await service.ensure_connector_id_available(connector_id="my_server")
        with pytest.raises(ConnectorConfigError) as error:
            await service.ensure_connector_id_available(connector_id="gmail")
    finally:
        await service.close()

    assert error.value.error_code == "connector_id_reserved"
    assert service.connectors_db_path == connectors_dir / "connectors.db"
    assert not connectors_dir.exists()


async def test_snapshot_contains_no_tools_when_binding_is_pending(tmp_path: Path) -> None:
    """A pending binding is never part of the active snapshot that feeds agent tools."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        await service.register_pending_binding(request=_pending_request(connector_id="my_server"))
        snapshot = service.read_active_snapshot_sync()
    finally:
        await service.close()

    assert snapshot.bindings == ()


async def test_reset_empties_credential_sets_needs_login_and_keeps_policies_and_auth_method_when_signed_in(
    tmp_path: Path,
) -> None:
    """Logout keeps the server, its policies and its auth method; it drops tokens and tools."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer() as conformance_server:
        try:
            await _sign_in_token_server(service=service, connector_id="my_server", url=conformance_server.url)
            await service.set_policy(
                connector_id="my_server", action_id="sample_read_item", mode=ActionPolicyMode.ALLOW
            )
            assert _read_rows(
                connectors_dir=connectors_dir, sql="SELECT access_token FROM provider_credentials"
            ) == [(_STORED_TOKEN,)]

            status: ConnectionStatusDAO = await service.reset_binding_to_pending_login(
                connector_id="my_server"
            )
            active_after_reset = service.read_active_snapshot_sync()
        finally:
            await service.close()

    assert status.status == "needs_login"
    assert status.auth_method is ConnectorAuthMethod.API_TOKEN
    assert active_after_reset.bindings == ()
    assert _read_rows(
        connectors_dir=connectors_dir,
        sql="SELECT status, last_error_code, auth_method, granted_scopes_json FROM provider_connections",
    ) == [("needs_login", None, "api_token", "[]")]
    assert _read_rows(
        connectors_dir=connectors_dir,
        sql="SELECT access_token, refresh_token, token_type, session_key, extra_secrets_json "
        "FROM provider_credentials",
    ) == [(None, None, None, None, "{}")]
    assert _read_rows(
        connectors_dir=connectors_dir, sql="SELECT enabled, cached_actions_json FROM connector_bindings"
    ) == [(1, "[]")]
    assert _read_rows(
        connectors_dir=connectors_dir, sql="SELECT connector_id, action_id, mode FROM action_policies"
    ) == [("my_server", "sample_read_item", "allow")]


async def test_reset_advances_security_and_credential_versions_when_signed_in(tmp_path: Path) -> None:
    """Logout is a real change of who may do what, so every generation moves forward by one."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with McpConformanceServer() as conformance_server:
        try:
            await _sign_in_token_server(service=service, connector_id="my_server", url=conformance_server.url)
            versions_before = _read_rows(
                connectors_dir=connectors_dir,
                sql="SELECT c.security_version, c.credential_version, k.credential_version, b.security_version "
                "FROM provider_connections AS c JOIN provider_credentials AS k USING (connection_id) "
                "JOIN connector_bindings AS b USING (connection_id)",
            )
            await service.reset_binding_to_pending_login(connector_id="my_server")
        finally:
            await service.close()

    versions_after = _read_rows(
        connectors_dir=connectors_dir,
        sql="SELECT c.security_version, c.credential_version, k.credential_version, b.security_version "
        "FROM provider_connections AS c JOIN provider_credentials AS k USING (connection_id) "
        "JOIN connector_bindings AS b USING (connection_id)",
    )
    assert versions_before == [(1, 1, 1, 1)]
    assert versions_after == [(2, 2, 2, 2)]


async def test_reset_raises_not_connected_when_binding_missing(tmp_path: Path) -> None:
    """Resetting a server nobody saved (or somebody disconnected) is a typed not-connected error."""
    service: ConnectorService = ConnectorService.build(connectors_dir=tmp_path / "connectors")
    try:
        with pytest.raises(ConnectorNotConnectedError) as error:
            await service.reset_binding_to_pending_login(connector_id="my_server")
    finally:
        await service.close()

    assert error.value.error_code == "binding_not_connected"


async def test_inspection_never_creates_database_and_exposes_no_secret_when_reading(
    tmp_path: Path,
) -> None:
    """Inspection returns [] for a missing file, covers any status and never carries secret values."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        assert await service.inspect_bindings() == []
        assert not connectors_dir.exists()

        await service.register_pending_binding(request=_pending_request(connector_id="pending_one"))
        async with McpConformanceServer() as conformance_server:
            await _sign_in_token_server(service=service, connector_id="signed_in", url=conformance_server.url)
        rows_before: list[tuple] = _all_connection_and_binding_rows(connectors_dir=connectors_dir)

        everything: list[BindingInspectionDAO] = await service.inspect_bindings()
        only_signed_in: list[BindingInspectionDAO] = await service.inspect_bindings(
            adapter_ref=GENERIC_MCP_ADAPTER_REF, connector_id="signed_in"
        )
        other_adapter: list[BindingInspectionDAO] = await service.inspect_bindings(
            adapter_ref="tests.other:Adapter"
        )
    finally:
        await service.close()

    assert [(item.binding.connector_id, item.connection.status.value) for item in everything] == [
        ("pending_one", "needs_login"),
        ("signed_in", "connected"),
    ]
    assert {item.binding.connector_id: item.credential_empty for item in everything} == {
        "pending_one": True,
        "signed_in": False,
    }
    assert [item.binding.connector_id for item in only_signed_in] == ["signed_in"]
    assert other_adapter == []
    assert all(_STORED_TOKEN not in item.model_dump_json() for item in everything)
    assert all(_STORED_TOKEN not in repr(item) for item in everything)
    assert _all_connection_and_binding_rows(connectors_dir=connectors_dir) == rows_before
