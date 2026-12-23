"""Frozen schema-v1 connector databases for migration tests.

This module owns its own verbatim copy of the schema-v1 DDL (``SCHEMA_V1_FIXTURE``) and a builder
for every v1 row state the v1 -> v2 migration must handle. A drift test compares the copy with
``src.connectors.schema.SCHEMA_V1`` so neither can change silently.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

SCHEMA_V1_FIXTURE: str = """
CREATE TABLE IF NOT EXISTS provider_connections (
    connection_id TEXT PRIMARY KEY NOT NULL,
    provider_key TEXT NOT NULL UNIQUE,
    account_label TEXT NOT NULL CHECK (account_label IS NOT NULL AND length(account_label) >= 1),
    account_subject TEXT,
    auth_method TEXT NOT NULL CHECK (auth_method IN (
        'oauth_pkce', 'oauth_mcp', 'api_token', 'tdlib_phone', 'experimental_qr'
    )),
    status TEXT NOT NULL CHECK (status IN ('connected', 'reauth_required')),
    granted_scopes_json TEXT NOT NULL DEFAULT '[]',
    expires_at TEXT,
    last_error_code TEXT,
    security_version INTEGER NOT NULL DEFAULT 1 CHECK (security_version >= 1),
    credential_version INTEGER NOT NULL DEFAULT 1 CHECK (credential_version >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_credentials (
    connection_id TEXT PRIMARY KEY NOT NULL REFERENCES provider_connections(connection_id) ON DELETE CASCADE,
    credential_version INTEGER NOT NULL CHECK (credential_version >= 1),
    access_token TEXT,
    refresh_token TEXT,
    token_type TEXT,
    session_key TEXT,
    extra_secrets_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    CHECK (access_token IS NOT NULL OR refresh_token IS NOT NULL OR session_key IS NOT NULL OR extra_secrets_json != '{}')
);
CREATE TABLE IF NOT EXISTS connector_bindings (
    connector_id TEXT PRIMARY KEY NOT NULL,
    connection_id TEXT NOT NULL REFERENCES provider_connections(connection_id) ON DELETE CASCADE,
    transport_mode TEXT NOT NULL CHECK (transport_mode IN ('native', 'mcp_stdio', 'mcp_http')),
    adapter_ref TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    config_json TEXT NOT NULL DEFAULT '{}',
    cached_actions_json TEXT NOT NULL DEFAULT '[]',
    security_version INTEGER NOT NULL DEFAULT 1 CHECK (security_version >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_connector_bindings_connection ON connector_bindings (connection_id);
CREATE TABLE IF NOT EXISTS action_policies (
    policy_id TEXT PRIMARY KEY NOT NULL,
    connector_id TEXT NOT NULL REFERENCES connector_bindings(connector_id) ON DELETE CASCADE,
    action_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('allow', 'confirm', 'deny')),
    updated_at TEXT NOT NULL,
    UNIQUE (connector_id, action_id)
);
CREATE TABLE IF NOT EXISTS action_audit_log (
    audit_id TEXT PRIMARY KEY NOT NULL,
    connector_id TEXT NOT NULL,
    connection_id TEXT,
    action_id TEXT NOT NULL,
    action_class TEXT NOT NULL CHECK (action_class IN ('read', 'mutating')),
    decision TEXT NOT NULL CHECK (decision IN (
        'allowed', 'confirmed', 'denied_policy', 'denied_scope', 'denied_user', 'denied_headless',
        'denied_stale', 'denied_oversized', 'blocked_unavailable', 'cancelled'
    )),
    outcome TEXT NOT NULL CHECK (outcome IN ('succeeded', 'partial', 'failed', 'blocked', 'uncertain', 'cancelled')),
    summary_redacted TEXT NOT NULL CHECK (length(summary_redacted) <= 512),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_action_audit_connector_created ON action_audit_log (connector_id, created_at);
"""

FIXTURE_TIMESTAMP: str = "2026-01-02T03:04:05+00:00"
DEFAULT_SERVER_URL: str = "http://127.0.0.1:9/mcp/"
MARKER_KEY: str = "credential_free_marker"
V1_GENERIC_MCP_ADAPTER_REF_TEXT: str = "src.connectors.mcp.adapter:GenericMcpConnectorAdapter"

# Non-default versions prove that the migration copies counters and never bumps them.
FIXTURE_SECURITY_VERSION: int = 4
FIXTURE_CREDENTIAL_VERSION: int = 3


class V1RowKind(str, Enum):
    """Every v1 row state the migration must handle (spec 121 section 8.7.5 and 8.7.6)."""

    CONNECTED_OAUTH_MCP = "connected_oauth_mcp"
    API_TOKEN_MCP = "api_token_mcp"
    REAUTH_REQUIRED_MCP = "reauth_required_mcp"
    STDIO_MCP = "stdio_mcp"
    GMAIL = "gmail"
    LEGACY_PENDING = "legacy_pending"
    LEGACY_OPEN = "legacy_open"
    LEGACY_UNRECOGNISED = "legacy_unrecognised"


@dataclass(frozen=True)
class V1ServerFixture:
    """Identity and secrets written for one fixture row kind."""

    kind: V1RowKind
    connector_id: str
    connection_id: str
    provider_key: str
    access_token: Optional[str]
    refresh_token: Optional[str]


@dataclass(frozen=True)
class _RowSpec:
    """Column values of one fixture kind (private; the public view is V1ServerFixture)."""

    connector_id: str
    auth_method: str
    status: str
    last_error_code: Optional[str]
    transport_mode: str
    adapter_ref: Optional[str]
    auth_mode: str
    access_token: Optional[str]
    refresh_token: Optional[str]
    extra_secrets: dict[str, str]
    granted_scopes: tuple[str, ...]


_MARKER_EXTRA: dict[str, str] = {MARKER_KEY: "fixture-marker-value"}

_ROW_SPECS: dict[V1RowKind, _RowSpec] = {
    V1RowKind.CONNECTED_OAUTH_MCP: _RowSpec(
        connector_id="my_mcp",
        auth_method="oauth_mcp",
        status="connected",
        last_error_code=None,
        transport_mode="mcp_http",
        adapter_ref=V1_GENERIC_MCP_ADAPTER_REF_TEXT,
        auth_mode="oauth_mcp",
        access_token="fixture-oauth-access-token",
        refresh_token="fixture-oauth-refresh-token",
        extra_secrets={
            "mcp_oauth_client_id": "fixture-client-id",
            "mcp_oauth_token_endpoint": "http://127.0.0.1:9/token",
        },
        granted_scopes=("items.write",),
    ),
    V1RowKind.API_TOKEN_MCP: _RowSpec(
        connector_id="token_mcp",
        auth_method="api_token",
        status="connected",
        last_error_code=None,
        transport_mode="mcp_http",
        adapter_ref=V1_GENERIC_MCP_ADAPTER_REF_TEXT,
        auth_mode="api_token",
        access_token="fixture-static-api-token",
        refresh_token=None,
        extra_secrets={},
        granted_scopes=(),
    ),
    V1RowKind.REAUTH_REQUIRED_MCP: _RowSpec(
        connector_id="lost_mcp",
        auth_method="oauth_mcp",
        status="reauth_required",
        last_error_code="mcp_http_401",
        transport_mode="mcp_http",
        adapter_ref=V1_GENERIC_MCP_ADAPTER_REF_TEXT,
        auth_mode="oauth_mcp",
        access_token="fixture-lost-access-token",
        refresh_token="fixture-lost-refresh-token",
        extra_secrets={},
        granted_scopes=(),
    ),
    V1RowKind.STDIO_MCP: _RowSpec(
        connector_id="stdio_mcp",
        auth_method="api_token",
        status="connected",
        last_error_code=None,
        transport_mode="mcp_stdio",
        adapter_ref=V1_GENERIC_MCP_ADAPTER_REF_TEXT,
        auth_mode="api_token",
        access_token="fixture-stdio-token",
        refresh_token=None,
        extra_secrets={},
        granted_scopes=(),
    ),
    V1RowKind.GMAIL: _RowSpec(
        connector_id="gmail",
        auth_method="oauth_pkce",
        status="connected",
        last_error_code=None,
        transport_mode="native",
        adapter_ref=None,
        auth_mode="oauth_pkce",
        access_token="fixture-gmail-access-token",
        refresh_token="fixture-gmail-refresh-token",
        extra_secrets={},
        granted_scopes=("https://www.googleapis.com/auth/gmail.readonly",),
    ),
    V1RowKind.LEGACY_PENDING: _RowSpec(
        connector_id="pending_mcp",
        auth_method="oauth_mcp",
        status="reauth_required",
        last_error_code="login_required",
        transport_mode="mcp_http",
        adapter_ref=V1_GENERIC_MCP_ADAPTER_REF_TEXT,
        auth_mode="oauth_mcp",
        access_token=None,
        refresh_token=None,
        extra_secrets=_MARKER_EXTRA,
        granted_scopes=(),
    ),
    V1RowKind.LEGACY_OPEN: _RowSpec(
        connector_id="open_mcp",
        auth_method="api_token",
        status="connected",
        last_error_code=None,
        transport_mode="mcp_http",
        adapter_ref=V1_GENERIC_MCP_ADAPTER_REF_TEXT,
        auth_mode="none",
        access_token=None,
        refresh_token=None,
        extra_secrets=_MARKER_EXTRA,
        granted_scopes=(),
    ),
    V1RowKind.LEGACY_UNRECOGNISED: _RowSpec(
        connector_id="odd_mcp",
        auth_method="api_token",
        status="connected",
        last_error_code=None,
        transport_mode="mcp_http",
        adapter_ref=V1_GENERIC_MCP_ADAPTER_REF_TEXT,
        auth_mode="oauth_mcp",
        access_token=None,
        refresh_token=None,
        extra_secrets=_MARKER_EXTRA,
        granted_scopes=(),
    ),
}

ALL_V1_ROW_KINDS: tuple[V1RowKind, ...] = tuple(V1RowKind)
V1_TABLE_NAMES: tuple[str, ...] = (
    "provider_connections",
    "provider_credentials",
    "connector_bindings",
    "action_policies",
    "action_audit_log",
)


def _derived_id(*, kind: V1RowKind, offset: int) -> str:
    """Return a deterministic canonical UUID4 for one kind and purpose."""
    return str(uuid.UUID(int=ALL_V1_ROW_KINDS.index(kind) + 1 + offset, version=4))


def fixture_for(*, kind: V1RowKind) -> V1ServerFixture:
    """Return the deterministic identity of one fixture kind.

    Args:
        kind (V1RowKind): Row kind to describe.

    Returns:
        V1ServerFixture: Ids and secrets that ``build_v1_database`` writes for the kind.
    """
    spec: _RowSpec = _ROW_SPECS[kind]
    return V1ServerFixture(
        kind=kind,
        connector_id=spec.connector_id,
        connection_id=_derived_id(kind=kind, offset=0),
        provider_key=spec.connector_id,
        access_token=spec.access_token,
        refresh_token=spec.refresh_token,
    )


def _binding_config_json(*, spec: _RowSpec, server_url: str) -> str:
    """Return a valid secret-free binding config for the kind."""
    if spec.transport_mode == "native":
        return json.dumps({})
    server: dict[str, object] = (
        {"transport_mode": "mcp_stdio", "command": "python", "args": ["-m", "fixture_server"]}
        if spec.transport_mode == "mcp_stdio"
        else {"transport_mode": "mcp_http", "url": server_url, "oauth_redirect_port": 8765}
    )
    return json.dumps(
        {
            "connector_id": spec.connector_id,
            "display_name": spec.connector_id,
            "server": server,
            "auth_mode": spec.auth_mode,
            "read_only_upstream_tools": ["sample-read-item"],
        }
    )


def _insert_kind(*, database: sqlite3.Connection, kind: V1RowKind, server_url: str) -> None:
    """Insert connection, credential, binding, policy and audit rows for one kind."""
    spec: _RowSpec = _ROW_SPECS[kind]
    identity: V1ServerFixture = fixture_for(kind=kind)
    database.execute(
        "INSERT INTO provider_connections (connection_id, provider_key, account_label, account_subject, "
        "auth_method, status, granted_scopes_json, expires_at, last_error_code, security_version, "
        "credential_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            identity.connection_id,
            identity.provider_key,
            spec.connector_id,
            f"subject-{spec.connector_id}",
            spec.auth_method,
            spec.status,
            json.dumps(list(spec.granted_scopes)),
            None,
            spec.last_error_code,
            FIXTURE_SECURITY_VERSION,
            FIXTURE_CREDENTIAL_VERSION,
            FIXTURE_TIMESTAMP,
            FIXTURE_TIMESTAMP,
        ),
    )
    database.execute(
        "INSERT INTO provider_credentials (connection_id, credential_version, access_token, refresh_token, "
        "token_type, session_key, extra_secrets_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            identity.connection_id,
            FIXTURE_CREDENTIAL_VERSION,
            spec.access_token,
            spec.refresh_token,
            "Bearer" if spec.access_token else None,
            None,
            json.dumps(spec.extra_secrets),
            FIXTURE_TIMESTAMP,
        ),
    )
    database.execute(
        "INSERT INTO connector_bindings (connector_id, connection_id, transport_mode, adapter_ref, enabled, "
        "config_json, cached_actions_json, security_version, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 1, ?, '[]', ?, ?, ?)",
        (
            spec.connector_id,
            identity.connection_id,
            spec.transport_mode,
            spec.adapter_ref,
            _binding_config_json(spec=spec, server_url=server_url),
            FIXTURE_SECURITY_VERSION,
            FIXTURE_TIMESTAMP,
            FIXTURE_TIMESTAMP,
        ),
    )
    database.execute(
        "INSERT INTO action_policies (policy_id, connector_id, action_id, mode, updated_at) "
        "VALUES (?, ?, 'sample_read_item', 'allow', ?)",
        (_derived_id(kind=kind, offset=100), spec.connector_id, FIXTURE_TIMESTAMP),
    )
    database.execute(
        "INSERT INTO action_audit_log (audit_id, connector_id, connection_id, action_id, action_class, "
        "decision, outcome, summary_redacted, created_at) "
        "VALUES (?, ?, ?, 'sample_read_item', 'read', 'allowed', 'succeeded', 'fixture audit row', ?)",
        (_derived_id(kind=kind, offset=200), spec.connector_id, identity.connection_id, FIXTURE_TIMESTAMP),
    )


def build_v1_database(
    *,
    database_path: Path,
    kinds: tuple[V1RowKind, ...] = ALL_V1_ROW_KINDS,
    journal_mode: str = "WAL",
    server_url: str = DEFAULT_SERVER_URL,
) -> None:
    """Create a real schema-v1 ``connectors.db`` holding one row set per requested kind.

    Args:
        database_path (Path): File to create (its directory must exist).
        kinds (tuple[V1RowKind, ...]): Row kinds to insert; empty creates an empty v1 file.
        journal_mode (str): SQLite journal mode written into the file.
        server_url (str): URL stored in the HTTP binding configs.
    """
    database: sqlite3.Connection = sqlite3.connect(database_path, isolation_level=None)
    try:
        database.execute(f"PRAGMA journal_mode={journal_mode}")
        database.execute("PRAGMA foreign_keys=ON")
        database.executescript(SCHEMA_V1_FIXTURE)
        database.execute("BEGIN")
        for kind in kinds:
            _insert_kind(database=database, kind=kind, server_url=server_url)
        database.execute("PRAGMA user_version = 1")
        database.execute("COMMIT")
    finally:
        database.close()
    database_path.chmod(0o600)


def build_half_created_v1_database(*, database_path: Path) -> None:
    """Create a ``user_version 0`` file holding only the frozen v1 ``provider_connections`` table."""
    first_table_ddl: str = SCHEMA_V1_FIXTURE.split("CREATE TABLE IF NOT EXISTS provider_credentials")[0]
    database: sqlite3.Connection = sqlite3.connect(database_path, isolation_level=None)
    try:
        database.executescript(first_table_ddl)
    finally:
        database.close()
    database_path.chmod(0o600)


def dump_logical_state(*, database_path: Path) -> dict[str, list[tuple[object, ...]]]:
    """Return every row of the five tables, sorted, for logical-equality assertions."""
    database: sqlite3.Connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    try:
        return {
            table: sorted(database.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
            for table in V1_TABLE_NAMES
        }
    finally:
        database.close()
