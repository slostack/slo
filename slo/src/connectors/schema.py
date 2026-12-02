"""SQLite schema v1 for connector accounts, bindings, policies and audit history."""

from __future__ import annotations

import sqlite3

from src.connectors.errors import ConnectorConfigError

SCHEMA_VERSION: int = 1
SCHEMA_V1: str = """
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


def migrate(*, connection: sqlite3.Connection) -> None:
    """Create schema v1 on a fresh database or leave an existing v1 database unchanged.

    Args:
        connection (sqlite3.Connection): Open SQLite connection configured by the repository.

    Raises:
        ConnectorConfigError: The file advertises a schema newer than this implementation supports.
        sqlite3.DatabaseError: SQLite cannot execute the schema statements.
    """
    schema_version: int = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if schema_version > SCHEMA_VERSION:
        raise ConnectorConfigError("unsupported_schema_version")
    if schema_version == SCHEMA_VERSION:
        return
    connection.executescript(SCHEMA_V1)
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
