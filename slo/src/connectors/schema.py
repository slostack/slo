"""SQLite schema for connector accounts, bindings, policies and audit history.

Schema v2 (spec 121) adds the ``none`` auth method, the ``needs_login`` status and the empty
credential row. ``SCHEMA_V1`` is frozen: it is the exact text of the original schema and is never
edited again, because the v1 -> v2 migration and its tests depend on it.
"""

from __future__ import annotations

import logging
import sqlite3

from src.connectors.errors import ConnectorConfigError

_LOGGER: logging.Logger = logging.getLogger(__name__)

SCHEMA_VERSION: int = 2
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


_PROVIDER_CONNECTIONS_V2_DDL: str = """
CREATE TABLE {table_name} (
    connection_id TEXT PRIMARY KEY NOT NULL,
    provider_key TEXT NOT NULL UNIQUE,
    account_label TEXT NOT NULL CHECK (account_label IS NOT NULL AND length(account_label) >= 1),
    account_subject TEXT,
    auth_method TEXT NOT NULL CHECK (auth_method IN (
        'oauth_pkce', 'oauth_mcp', 'api_token', 'tdlib_phone', 'experimental_qr', 'none'
    )),
    status TEXT NOT NULL CHECK (status IN ('connected', 'reauth_required', 'needs_login')),
    granted_scopes_json TEXT NOT NULL DEFAULT '[]',
    expires_at TEXT,
    last_error_code TEXT,
    security_version INTEGER NOT NULL DEFAULT 1 CHECK (security_version >= 1),
    credential_version INTEGER NOT NULL DEFAULT 1 CHECK (credential_version >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)"""

_PROVIDER_CREDENTIALS_V2_DDL: str = """
CREATE TABLE {table_name} (
    connection_id TEXT PRIMARY KEY NOT NULL REFERENCES provider_connections(connection_id) ON DELETE CASCADE,
    credential_version INTEGER NOT NULL CHECK (credential_version >= 1),
    access_token TEXT,
    refresh_token TEXT,
    token_type TEXT,
    session_key TEXT,
    extra_secrets_json TEXT NOT NULL DEFAULT '{{}}',
    updated_at TEXT NOT NULL
)"""
# Both templates are filled with str.format(table_name=...). Literal braces are doubled ('{{}}' above) so
# format() leaves exactly one '{}' in the SQL.

_UNTOUCHED_TABLES_AND_INDEXES: str = SCHEMA_V1[
    SCHEMA_V1.index("CREATE TABLE IF NOT EXISTS connector_bindings") :
]

# Fresh files: plain CREATE statements (no IF NOT EXISTS), so a conflicting object fails loudly and the
# surrounding transaction rolls the whole creation back.
SCHEMA_V2: str = (
    _PROVIDER_CONNECTIONS_V2_DDL.format(table_name="provider_connections")
    + ";\n"
    + _PROVIDER_CREDENTIALS_V2_DDL.format(table_name="provider_credentials")
    + ";\n"
    + _UNTOUCHED_TABLES_AND_INDEXES.replace(" IF NOT EXISTS", "")
)

_V1_TABLE_NAMES: tuple[str, ...] = (
    "provider_connections",
    "provider_credentials",
    "connector_bindings",
    "action_policies",
    "action_audit_log",
)

# Step E of spec 121 section 8.7.4: classify legacy marker rows left by an unreleased design draft.
# CASE guards keep json_each/json_extract away from invalid JSON regardless of evaluation order.
_CLASSIFY_LEGACY_MARKER_ROWS_SQL: str = """
CREATE TEMP TABLE legacy_marker_kind AS
SELECT c.connection_id AS connection_id,
       CASE
         WHEN c.status = 'reauth_required' AND c.last_error_code = 'login_required' THEN 'pending'
         WHEN c.status = 'connected' AND c.auth_method = 'api_token'
              AND EXISTS (SELECT 1 FROM connector_bindings b
                          WHERE b.connection_id = c.connection_id
                            AND CASE WHEN json_valid(b.config_json)
                                     THEN json_extract(b.config_json, '$.auth_mode') = 'none'
                                     ELSE 0 END) THEN 'open'
       END AS kind
FROM provider_connections c JOIN provider_credentials r ON r.connection_id = c.connection_id
WHERE r.access_token IS NULL AND r.refresh_token IS NULL AND r.session_key IS NULL
  AND CASE WHEN json_valid(r.extra_secrets_json)
           THEN (SELECT count(*) FROM json_each(r.extra_secrets_json)) = 1
                AND json_extract(r.extra_secrets_json, '$.credential_free_marker') IS NOT NULL
           ELSE 0 END
"""

# Step G: every column is copied; CASE changes only recognised legacy rows.
_COPY_CONNECTIONS_SQL: str = """
INSERT INTO provider_connections_v2
  (connection_id, provider_key, account_label, account_subject, auth_method, status, granted_scopes_json,
   expires_at, last_error_code, security_version, credential_version, created_at, updated_at)
SELECT c.connection_id, c.provider_key, c.account_label, c.account_subject,
       CASE WHEN k.kind = 'open' THEN 'none' ELSE c.auth_method END,
       CASE WHEN k.kind = 'pending' THEN 'needs_login' ELSE c.status END,
       c.granted_scopes_json, c.expires_at,
       CASE WHEN k.kind = 'pending' THEN NULL ELSE c.last_error_code END,
       c.security_version, c.credential_version, c.created_at, c.updated_at
FROM provider_connections c LEFT JOIN legacy_marker_kind k ON k.connection_id = c.connection_id
"""

_COPY_CREDENTIALS_SQL: str = """
INSERT INTO provider_credentials_v2
  (connection_id, credential_version, access_token, refresh_token, token_type, session_key, extra_secrets_json, updated_at)
SELECT r.connection_id, r.credential_version, r.access_token, r.refresh_token, r.token_type, r.session_key,
       CASE WHEN k.kind IS NOT NULL THEN '{}' ELSE r.extra_secrets_json END, r.updated_at
FROM provider_credentials r LEFT JOIN legacy_marker_kind k ON k.connection_id = r.connection_id
"""


class _MigrationCheckError(Exception):
    """A post-copy integrity check of the migration failed."""


def read_user_version(*, connection: sqlite3.Connection) -> int:
    """Return ``PRAGMA user_version``.

    The single owner of this read: ``migrate``, ``needs_v1_to_v2_upgrade`` and the repository's
    future-version guard all call it.

    Args:
        connection (sqlite3.Connection): Open SQLite connection.

    Returns:
        int: The stamped schema version (0 for a new file).
    """
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def needs_v1_to_v2_upgrade(*, connection: sqlite3.Connection) -> bool:
    """Report whether the file is a v1 database that must be upgraded.

    True when ``user_version`` is 1, or when it is 0 but ``provider_connections`` already exists (a
    v1-era file whose stamp was lost, or that a crash left half-created). It looks at
    ``provider_connections`` only; it does not require the other tables.

    Args:
        connection (sqlite3.Connection): Open SQLite connection.

    Returns:
        bool: True when the v1 -> v2 upgrade path applies.
    """
    current_version: int = read_user_version(connection=connection)
    if current_version == 1:
        return True
    if current_version != 0:
        return False
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'provider_connections'"
        ).fetchone()
        is not None
    )


def complete_v1_tables(*, connection: sqlite3.Connection) -> None:
    """Add any missing v1 table to a version-0 file that already holds ``provider_connections``.

    Runs the frozen ``SCHEMA_V1`` (every statement is ``CREATE ... IF NOT EXISTS``), so it adds only
    what is missing and changes no row. It runs outside a transaction, is safe to repeat, and does
    nothing for any other file. It does not catch ``sqlite3.Error``: a corrupt file is set aside by
    the repository and any other error is re-raised unchanged.

    Args:
        connection (sqlite3.Connection): Open SQLite connection.
    """
    if read_user_version(connection=connection) != 0:
        return
    if not needs_v1_to_v2_upgrade(connection=connection):
        return
    connection.executescript(SCHEMA_V1)


def has_connector_rows(*, connection: sqlite3.Connection) -> bool:
    """Report whether any of the five tables holds a row.

    Used only to decide whether a v1 file needs a backup. Callers run ``complete_v1_tables`` first,
    so every table exists.

    Args:
        connection (sqlite3.Connection): Open SQLite connection.

    Returns:
        bool: True when at least one row exists.
    """
    return any(
        connection.execute(f"SELECT 1 FROM {table_name} LIMIT 1").fetchone() is not None
        for table_name in _V1_TABLE_NAMES
    )


def migrate(*, connection: sqlite3.Connection) -> None:
    """Bring a connection's database to ``SCHEMA_VERSION``.

    The order matters: the upgrade test comes before the ``current == 0`` test, so a version-0 file
    with ``provider_connections`` is upgraded, never re-created.

    Args:
        connection (sqlite3.Connection): Open SQLite connection configured by the repository.

    Raises:
        ConnectorConfigError: ``unsupported_schema_version``; ``schema_migration_failed`` (the file is
            still v1, or unchanged at version 0 when a fresh create failed).
    """
    current_version: int = read_user_version(connection=connection)
    if current_version > SCHEMA_VERSION:
        raise ConnectorConfigError("unsupported_schema_version")
    if needs_v1_to_v2_upgrade(connection=connection):
        complete_v1_tables(connection=connection)
        _migrate_v1_to_v2(connection=connection)
        return
    if current_version == 0:
        _create_fresh_v2(connection=connection)


def _create_fresh_v2(*, connection: sqlite3.Connection) -> None:
    """Create a new file in ONE transaction, so a crash never leaves tables without a version stamp.

    Args:
        connection (sqlite3.Connection): Open SQLite connection to a version-0 file.

    Raises:
        ConnectorConfigError: ``schema_migration_failed``; the file is left as it was.
    """
    try:
        connection.executescript(
            f"BEGIN IMMEDIATE; {SCHEMA_V2}; PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;"
        )
    except sqlite3.Error as error:
        _roll_back_quietly(connection=connection)
        _LOGGER.warning("connectors.db fresh schema creation failed: %s", error)
        raise ConnectorConfigError("schema_migration_failed") from None


def _migrate_v1_to_v2(*, connection: sqlite3.Connection) -> None:
    """Rebuild ``provider_connections`` and ``provider_credentials`` as v2 in one transaction.

    Steps B to M of spec 121 section 8.7.4. Foreign keys are switched off outside the transaction
    (SQLite ignores the pragma inside one) so dropping the parent cannot cascade-delete children, and
    are switched back on in ``finally``.

    Args:
        connection (sqlite3.Connection): Open SQLite connection to a v1 file.

    Raises:
        ConnectorConfigError: ``schema_migration_failed``; rolled back, the file is still v1.
    """
    foreign_keys_were_on: bool = bool(connection.execute("PRAGMA foreign_keys").fetchone()[0])
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        if read_user_version(connection=connection) >= SCHEMA_VERSION:
            connection.execute("ROLLBACK")
            return
        _rebuild_connection_tables(connection=connection)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.execute("COMMIT")
    except (sqlite3.Error, _MigrationCheckError) as error:
        _roll_back_quietly(connection=connection)
        _LOGGER.warning("connectors.db v1 -> v2 migration failed: %s", error)
        raise ConnectorConfigError("schema_migration_failed") from None
    finally:
        if foreign_keys_were_on:
            connection.execute("PRAGMA foreign_keys = ON")


def _rebuild_connection_tables(*, connection: sqlite3.Connection) -> None:
    """Run steps E to K inside the caller's open transaction."""
    counts_before: tuple[int, int] = _count_connection_rows(connection=connection, suffix="")
    connection.execute(_CLASSIFY_LEGACY_MARKER_ROWS_SQL)
    connection.execute(_PROVIDER_CONNECTIONS_V2_DDL.format(table_name="provider_connections_v2"))
    connection.execute(_PROVIDER_CREDENTIALS_V2_DDL.format(table_name="provider_credentials_v2"))
    connection.execute(_COPY_CONNECTIONS_SQL)
    connection.execute(_COPY_CREDENTIALS_SQL)
    if _count_connection_rows(connection=connection, suffix="_v2") != counts_before:
        raise _MigrationCheckError("row counts differ after copy")
    connection.execute("DROP TABLE temp.legacy_marker_kind")
    connection.execute("DROP TABLE provider_credentials")
    connection.execute("DROP TABLE provider_connections")
    connection.execute("ALTER TABLE provider_connections_v2 RENAME TO provider_connections")
    connection.execute("ALTER TABLE provider_credentials_v2 RENAME TO provider_credentials")
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        raise _MigrationCheckError("dangling foreign keys after rebuild")
    if [row[0] for row in connection.execute("PRAGMA integrity_check").fetchall()] != ["ok"]:
        raise _MigrationCheckError("integrity_check did not report ok")


def _count_connection_rows(*, connection: sqlite3.Connection, suffix: str) -> tuple[int, int]:
    """Count rows of the connection and credential tables (``suffix`` selects the rebuilt copies)."""
    return (
        int(connection.execute(f"SELECT count(*) FROM provider_connections{suffix}").fetchone()[0]),
        int(connection.execute(f"SELECT count(*) FROM provider_credentials{suffix}").fetchone()[0]),
    )


def _roll_back_quietly(*, connection: sqlite3.Connection) -> None:
    """Roll back an open transaction left by a failed step; a failing rollback must not mask the cause."""
    if not connection.in_transaction:
        return
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        return
