"""Channel queue schema v1 (108.1; overview §3.1).

Migrations are additive: each slice adds a new ``user_version`` and never edits
past ones. The one exception is V4, which rebuilds ``messages`` to widen the
``message_type`` CHECK constraint (SQLite cannot alter a CHECK; spec 113.a.2.5 §7).
This module owns the DDL of every version and the migration entry point.
"""

from __future__ import annotations

import sqlite3

__all__ = ["SCHEMA_V1", "SCHEMA_V2", "SCHEMA_V3", "SCHEMA_V4_MESSAGES", "SCHEMA_VERSION", "migrate"]

SCHEMA_VERSION: int = 4
"""Current ``PRAGMA user_version`` this build migrates to."""

SCHEMA_V1: str = """
CREATE TABLE channels(
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    name         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE participants(
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL CHECK(kind IN ('user','agent','system')),
    name         TEXT NOT NULL,
    channel_id   TEXT REFERENCES channels(id),
    external_ref TEXT,
    status       TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed')),
    last_seen_at TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE(channel_id, external_ref)
);

CREATE TABLE messages(
    id               TEXT PRIMARY KEY,
    agent_session_id TEXT NOT NULL,
    sender_id        TEXT NOT NULL REFERENCES participants(id),
    sender_name      TEXT NOT NULL,
    recipient_id     TEXT NOT NULL REFERENCES participants(id),
    recipient_name   TEXT NOT NULL,
    sent_at          TEXT NOT NULL,
    accepted_at      TEXT,
    message_contents TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    message_index    INTEGER NOT NULL,
    forced_at        TEXT,
    message_type     TEXT NOT NULL DEFAULT 'prompt'
                     CHECK(message_type IN ('prompt','note','notice','reply')),
    in_reply_to_id   TEXT REFERENCES messages(id),
    channel_id       TEXT REFERENCES channels(id),
    cancelled_at     TEXT,
    cancel_reason    TEXT,
    UNIQUE(agent_session_id, message_index)
);

CREATE INDEX inbound_pending  ON messages(recipient_id, accepted_at, cancelled_at, message_index);
CREATE INDEX outbound_pending ON messages(channel_id, recipient_id, accepted_at);
CREATE INDEX conversation     ON messages(agent_session_id, message_index);
"""
"""DDL for schema version 1: channels, participants, messages (overview §3.1)."""

SCHEMA_V2: str = """
ALTER TABLE messages ADD COLUMN coalesce_key TEXT;

CREATE INDEX coalesce_pending ON messages(recipient_id, sender_id, coalesce_key)
    WHERE accepted_at IS NULL AND cancelled_at IS NULL AND coalesce_key IS NOT NULL;
"""
"""DDL for schema version 2: coalesce key for superseding notices (108.3 §4)."""

SCHEMA_V3: str = """
ALTER TABLE participants ADD COLUMN durable_inbox INTEGER NOT NULL DEFAULT 0
    CHECK(durable_inbox IN (0, 1));
"""
"""DDL for schema version 3: the durable session inbox (108.3 §6).

An interactive session's agent participant keeps its inbox while it is closed:
rows from other agents and systems wait until the session opens again. Every
other agent participant (a finished workflow or child) refuses sends once closed.
"""

_MESSAGE_COLUMNS_V4: str = (
    "id, agent_session_id, sender_id, sender_name, recipient_id, recipient_name, sent_at, accepted_at, "
    "message_contents, created_at, message_index, forced_at, message_type, in_reply_to_id, channel_id, "
    "cancelled_at, cancel_reason, coalesce_key"
)

SCHEMA_V4_MESSAGES: str = """
CREATE TABLE messages_v4(
    id               TEXT PRIMARY KEY,
    agent_session_id TEXT NOT NULL,
    sender_id        TEXT NOT NULL REFERENCES participants(id),
    sender_name      TEXT NOT NULL,
    recipient_id     TEXT NOT NULL REFERENCES participants(id),
    recipient_name   TEXT NOT NULL,
    sent_at          TEXT NOT NULL,
    accepted_at      TEXT,
    message_contents TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    message_index    INTEGER NOT NULL,
    forced_at        TEXT,
    message_type     TEXT NOT NULL DEFAULT 'prompt'
                     CHECK(message_type IN ('prompt','note','notice','reply','configure','configured')),
    in_reply_to_id   TEXT REFERENCES messages(id),
    channel_id       TEXT REFERENCES channels(id),
    cancelled_at     TEXT,
    cancel_reason    TEXT,
    coalesce_key     TEXT,
    UNIQUE(agent_session_id, message_index)
);
"""
"""DDL for the V4 ``messages`` table: V3 columns, ``message_type`` CHECK widened (113.a.2.5 §7.1)."""

_RECREATE_MESSAGE_INDEXES_V4: tuple[str, ...] = (
    "CREATE INDEX inbound_pending  ON messages(recipient_id, accepted_at, cancelled_at, message_index)",
    "CREATE INDEX outbound_pending ON messages(channel_id, recipient_id, accepted_at)",
    "CREATE INDEX conversation     ON messages(agent_session_id, message_index)",
    "CREATE INDEX coalesce_pending ON messages(recipient_id, sender_id, coalesce_key) "
    "WHERE accepted_at IS NULL AND cancelled_at IS NULL AND coalesce_key IS NOT NULL",
)


def _rebuild_messages_for_v4(*, connection: sqlite3.Connection) -> None:
    """Rebuild ``messages`` with the widened ``message_type`` CHECK (113.a.2.5 §7.1).

    Foreign keys are switched off outside the transaction (SQLite ignores the
    pragma inside one). A dangling reference after the copy rolls everything
    back, so a bad file is never half migrated.

    Args:
        connection (sqlite3.Connection): Autocommit connection to migrate.

    Raises:
        sqlite3.IntegrityError: ``PRAGMA foreign_key_check`` found violations.
    """
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(SCHEMA_V4_MESSAGES.strip())
            connection.execute(
                f"INSERT INTO messages_v4 ({_MESSAGE_COLUMNS_V4}) SELECT {_MESSAGE_COLUMNS_V4} FROM messages"
            )
            connection.execute("DROP TABLE messages")
            connection.execute("ALTER TABLE messages_v4 RENAME TO messages")
            for index_ddl in _RECREATE_MESSAGE_INDEXES_V4:
                connection.execute(index_ddl)
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise sqlite3.IntegrityError("Schema v4 rebuild left dangling foreign keys.")
            connection.execute("PRAGMA user_version = 4")
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def migrate(*, connection: sqlite3.Connection) -> None:
    """Bring the database up to the current schema version.

    Applies pending migrations in order and stamps ``PRAGMA user_version``.
    Version 0 → 1 creates all three tables and their indexes; version 1 → 2
    adds the ``messages.coalesce_key`` column and its partial supersede index;
    version 2 → 3 adds ``participants.durable_inbox``; version 3 → 4 rebuilds
    ``messages`` to allow the ``configure`` and ``configured`` message types.

    Args:
        connection (sqlite3.Connection): Open database connection to migrate.
    """
    current: int = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if current < 1:
        connection.executescript(SCHEMA_V1)
        connection.execute("PRAGMA user_version = 1")
        connection.commit()
    if current < 2:
        connection.executescript(SCHEMA_V2)
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
    if current < 3:
        connection.executescript(SCHEMA_V3)
        connection.execute("PRAGMA user_version = 3")
        connection.commit()
    if current < 4:
        _rebuild_messages_for_v4(connection=connection)
