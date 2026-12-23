"""Schema v1 -> v2 migration journeys against real SQLite files and the real repository."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

import pytest
from mcp.server.auth.provider import AccessToken

from src.connectors import schema
from src.connectors.dao import (
    ConnectionStatusDAO,
    ConnectorActionResultDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
)
from src.connectors.database_backup import ConnectorDatabaseBackup
from src.connectors.errors import ConnectorConfigError
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.redactor import SecretRedactor
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService
from tests.connectors._mcp_conformance_server import McpConformanceServer
from tests.connectors._v1_fixture_databases import (
    ALL_V1_ROW_KINDS,
    FIXTURE_CREDENTIAL_VERSION,
    FIXTURE_SECURITY_VERSION,
    SCHEMA_V1_FIXTURE,
    V1_TABLE_NAMES,
    V1RowKind,
    build_half_created_v1_database,
    build_v1_database,
    dump_logical_state,
    fixture_for,
)
from tests.connectors.test_repository import _launch_repository_opener, _read_open_result

_BACKUP_NAME_PATTERN: re.Pattern[str] = re.compile(r"^connectors\.db\.pre-v2-\d{8}T\d{6}\d{6}Z$")
_NON_LEGACY_KINDS: tuple[V1RowKind, ...] = (
    V1RowKind.CONNECTED_OAUTH_MCP,
    V1RowKind.API_TOKEN_MCP,
    V1RowKind.REAUTH_REQUIRED_MCP,
    V1RowKind.STDIO_MCP,
    V1RowKind.GMAIL,
)


async def _open_and_close(*, connectors_dir: Path) -> None:
    """Open a real repository (running any upgrade) and close it again."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    await repository.open()
    await repository.close()


def _user_version(*, database_path: Path) -> int:
    """Read PRAGMA user_version through a plain read-only connection."""
    database: sqlite3.Connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    try:
        return int(database.execute("PRAGMA user_version").fetchone()[0])
    finally:
        database.close()


def _backups(*, connectors_dir: Path) -> list[Path]:
    """List the pre-v2 backup files in a connectors directory."""
    return sorted(connectors_dir.glob("connectors.db.pre-v2-*"))


def _new_v1_directory(*, tmp_path: Path, kinds: tuple[V1RowKind, ...] = ALL_V1_ROW_KINDS) -> Path:
    """Create a private connectors directory holding a populated v1 database."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir(mode=0o700)
    build_v1_database(database_path=connectors_dir / "connectors.db", kinds=kinds)
    return connectors_dir


def _kind_rows(
    *, state: dict[str, list[tuple[object, ...]]], kind: V1RowKind
) -> dict[str, list[tuple[object, ...]]]:
    """Select the rows of every table that belong to one fixture kind."""
    identity = fixture_for(kind=kind)
    return {
        table: [row for row in rows if identity.connection_id in row or identity.connector_id in row]
        for table, rows in state.items()
    }


def _structure(*, database_path: Path) -> dict[str, object]:
    """Describe every table by columns, foreign keys, index shape and CHECK text (names normalised)."""
    database: sqlite3.Connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    try:
        description: dict[str, object] = {}
        for table in V1_TABLE_NAMES:
            sql_text: str = database.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()[0]
            indexes: list[tuple[object, ...]] = []
            for _seq, index_name, unique, origin, partial in database.execute(f"PRAGMA index_list({table})"):
                columns: tuple[object, ...] = tuple(
                    column[2] for column in database.execute(f"PRAGMA index_info({index_name})")
                )
                indexes.append((unique, origin, partial, columns))
            description[table] = {
                "columns": database.execute(f"PRAGMA table_info({table})").fetchall(),
                "foreign_keys": [
                    row[2:] for row in database.execute(f"PRAGMA foreign_key_list({table})").fetchall()
                ],
                "indexes": sorted(indexes, key=repr),
                "definition": " ".join(sql_text.split("(", 1)[1].split()),
            }
        return description
    finally:
        database.close()


def test_frozen_v1_ddl_matches_fixture_copy_when_schema_module_is_imported() -> None:
    """The frozen v1 DDL in the source and the fixture copy are byte-identical."""
    assert schema.SCHEMA_V1 == SCHEMA_V1_FIXTURE
    assert schema.SCHEMA_VERSION == 2


async def test_open_upgrades_v1_database_and_keeps_every_row_when_first_opened_read_write(
    tmp_path: Path,
) -> None:
    """The first read-write open turns a populated v1 file into v2 with every row unchanged."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=_NON_LEGACY_KINDS)
    database_path: Path = connectors_dir / "connectors.db"
    before: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)
    assert _user_version(database_path=database_path) == 1

    await _open_and_close(connectors_dir=connectors_dir)

    assert _user_version(database_path=database_path) == 2
    assert dump_logical_state(database_path=database_path) == before
    assert len(_backups(connectors_dir=connectors_dir)) == 1


async def test_open_changes_no_id_version_or_timestamp_when_upgrading(tmp_path: Path) -> None:
    """Ids, security and credential versions and timestamps survive the rebuild untouched."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path)
    database_path: Path = connectors_dir / "connectors.db"
    query: str = (
        "SELECT c.connection_id, c.provider_key, c.security_version, c.credential_version, c.created_at, "
        "c.updated_at, r.credential_version, r.updated_at, b.security_version, b.created_at "
        "FROM provider_connections c JOIN provider_credentials r USING (connection_id) "
        "JOIN connector_bindings b USING (connection_id) ORDER BY c.connection_id"
    )
    reader: sqlite3.Connection = sqlite3.connect(database_path)
    before: list[tuple[object, ...]] = reader.execute(query).fetchall()
    reader.close()

    await _open_and_close(connectors_dir=connectors_dir)

    reader = sqlite3.connect(database_path)
    after: list[tuple[object, ...]] = reader.execute(query).fetchall()
    reader.close()
    assert len(after) == len(ALL_V1_ROW_KINDS)
    assert after == before
    assert {row[2] for row in after} == {FIXTURE_SECURITY_VERSION}
    assert {row[3] for row in after} == {FIXTURE_CREDENTIAL_VERSION}


@pytest.mark.parametrize(
    "kind", [V1RowKind.REAUTH_REQUIRED_MCP, V1RowKind.API_TOKEN_MCP, V1RowKind.STDIO_MCP]
)
async def test_open_copies_reauth_required_api_token_and_stdio_rows_verbatim_when_upgrading(
    tmp_path: Path, kind: V1RowKind
) -> None:
    """Each non-OAuth row kind keeps its state and every column across the upgrade."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=(kind,))
    database_path: Path = connectors_dir / "connectors.db"
    before: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)

    await _open_and_close(connectors_dir=connectors_dir)

    assert dump_logical_state(database_path=database_path) == before
    reader: sqlite3.Connection = sqlite3.connect(database_path)
    (status,) = reader.execute("SELECT status FROM provider_connections").fetchone()
    reader.close()
    assert status == ("reauth_required" if kind is V1RowKind.REAUTH_REQUIRED_MCP else "connected")


async def test_open_keeps_gmail_binding_policies_and_audit_rows_when_upgrading(tmp_path: Path) -> None:
    """The three untouched tables and a non-MCP account survive verbatim."""
    connectors_dir: Path = _new_v1_directory(
        tmp_path=tmp_path, kinds=(V1RowKind.GMAIL, V1RowKind.CONNECTED_OAUTH_MCP)
    )
    database_path: Path = connectors_dir / "connectors.db"
    before: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)

    await _open_and_close(connectors_dir=connectors_dir)

    after: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)
    for table in ("connector_bindings", "action_policies", "action_audit_log"):
        assert after[table] == before[table]
        assert len(after[table]) == 2
    assert _kind_rows(state=after, kind=V1RowKind.GMAIL) == _kind_rows(state=before, kind=V1RowKind.GMAIL)


async def test_foreign_keys_and_cascades_still_work_when_database_was_upgraded(tmp_path: Path) -> None:
    """Children still reference the rebuilt parent, and deleting it cascades through every table."""
    connectors_dir: Path = _new_v1_directory(
        tmp_path=tmp_path, kinds=(V1RowKind.GMAIL, V1RowKind.CONNECTED_OAUTH_MCP)
    )
    await _open_and_close(connectors_dir=connectors_dir)
    gmail_connection_id: str = fixture_for(kind=V1RowKind.GMAIL).connection_id

    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    await repository.open()
    try:
        assert await repository.delete_connection_cascade(connection_id=gmail_connection_id)
    finally:
        await repository.close()

    reader: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    try:
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reader.execute("SELECT connector_id FROM connector_bindings").fetchall() == [("my_mcp",)]
        assert reader.execute("SELECT connector_id FROM action_policies").fetchall() == [("my_mcp",)]
        assert reader.execute("SELECT count(*) FROM provider_credentials").fetchone() == (1,)
        assert reader.execute("SELECT count(*) FROM provider_connections").fetchone() == (1,)
        referenced: set[str] = {
            row[2] for row in reader.execute("PRAGMA foreign_key_list(connector_bindings)")
        } | {row[2] for row in reader.execute("PRAGMA foreign_key_list(provider_credentials)")}
        assert referenced == {"provider_connections"}
    finally:
        reader.close()


async def test_open_converts_legacy_pending_row_to_needs_login_with_empty_credential_when_upgrading(
    tmp_path: Path,
) -> None:
    """A draft-era pending marker row becomes a real needs_login row with an empty credential."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=(V1RowKind.LEGACY_PENDING,))
    identity = fixture_for(kind=V1RowKind.LEGACY_PENDING)

    await _open_and_close(connectors_dir=connectors_dir)

    reader: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    try:
        assert reader.execute(
            "SELECT status, last_error_code, auth_method, security_version, credential_version "
            "FROM provider_connections WHERE connection_id = ?",
            (identity.connection_id,),
        ).fetchone() == (
            "needs_login",
            None,
            "oauth_mcp",
            FIXTURE_SECURITY_VERSION,
            FIXTURE_CREDENTIAL_VERSION,
        )
        assert reader.execute(
            "SELECT credential_version, access_token, refresh_token, session_key, extra_secrets_json "
            "FROM provider_credentials WHERE connection_id = ?",
            (identity.connection_id,),
        ).fetchone() == (FIXTURE_CREDENTIAL_VERSION, None, None, None, "{}")
    finally:
        reader.close()


async def test_open_converts_legacy_open_row_to_none_auth_method_when_upgrading(tmp_path: Path) -> None:
    """A draft-era open-server marker row becomes auth_method none with an empty credential."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=(V1RowKind.LEGACY_OPEN,))
    identity = fixture_for(kind=V1RowKind.LEGACY_OPEN)

    await _open_and_close(connectors_dir=connectors_dir)

    reader: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    try:
        assert reader.execute(
            "SELECT status, auth_method, security_version, credential_version FROM provider_connections "
            "WHERE connection_id = ?",
            (identity.connection_id,),
        ).fetchone() == ("connected", "none", FIXTURE_SECURITY_VERSION, FIXTURE_CREDENTIAL_VERSION)
        assert reader.execute(
            "SELECT access_token, refresh_token, session_key, extra_secrets_json FROM provider_credentials"
        ).fetchone() == (None, None, None, "{}")
    finally:
        reader.close()


async def test_open_leaves_unrecognised_legacy_row_unchanged_when_upgrading(tmp_path: Path) -> None:
    """A marker row matching neither draft pattern is valid v2 data and stays as it is."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=(V1RowKind.LEGACY_UNRECOGNISED,))
    database_path: Path = connectors_dir / "connectors.db"
    before: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)

    await _open_and_close(connectors_dir=connectors_dir)

    assert dump_logical_state(database_path=database_path) == before


async def test_second_open_changes_nothing_when_database_is_already_v2(tmp_path: Path) -> None:
    """Opening an upgraded file again neither rewrites rows nor makes another backup."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path)
    database_path: Path = connectors_dir / "connectors.db"
    await _open_and_close(connectors_dir=connectors_dir)
    after_first: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)
    first_structure: dict[str, object] = _structure(database_path=database_path)
    first_backups: list[Path] = _backups(connectors_dir=connectors_dir)

    await _open_and_close(connectors_dir=connectors_dir)

    assert dump_logical_state(database_path=database_path) == after_first
    assert _structure(database_path=database_path) == first_structure
    assert _backups(connectors_dir=connectors_dir) == first_backups
    assert len(first_backups) == 1
    assert _user_version(database_path=database_path) == 2


async def test_fresh_database_is_created_at_v2_without_backup_when_file_is_missing(tmp_path: Path) -> None:
    """A new connectors directory gets a v2 file directly and no backup."""
    connectors_dir: Path = tmp_path / "connectors"

    await _open_and_close(connectors_dir=connectors_dir)

    database_path: Path = connectors_dir / "connectors.db"
    assert _user_version(database_path=database_path) == 2
    reader: sqlite3.Connection = sqlite3.connect(database_path)
    try:
        table_names: set[str] = {
            row[0] for row in reader.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        reader.close()
    assert set(V1_TABLE_NAMES) <= table_names
    assert _backups(connectors_dir=connectors_dir) == []


async def test_failed_fresh_create_leaves_no_table_and_retry_succeeds_when_creation_is_obstructed(
    tmp_path: Path,
) -> None:
    """A view named like the last table fails the create; nothing is left behind and a retry works."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir(mode=0o700)
    database_path: Path = connectors_dir / "connectors.db"
    obstruction: sqlite3.Connection = sqlite3.connect(database_path)
    obstruction.execute("CREATE VIEW action_audit_log AS SELECT 1 AS obstruction")
    obstruction.commit()
    obstruction.close()

    with pytest.raises(ConnectorConfigError, match="schema_migration_failed"):
        await _open_and_close(connectors_dir=connectors_dir)

    reader: sqlite3.Connection = sqlite3.connect(database_path)
    assert reader.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == []
    assert reader.execute("PRAGMA user_version").fetchone() == (0,)
    reader.execute("DROP VIEW action_audit_log")
    reader.commit()
    reader.close()

    await _open_and_close(connectors_dir=connectors_dir)

    assert _user_version(database_path=database_path) == 2
    assert _backups(connectors_dir=connectors_dir) == []


async def test_open_upgrades_file_with_version_zero_but_v1_tables_when_version_stamp_was_lost(
    tmp_path: Path,
) -> None:
    """A v1-shaped file stamped 0 is upgraded and backed up, never re-created over its tables."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=_NON_LEGACY_KINDS)
    database_path: Path = connectors_dir / "connectors.db"
    stamp: sqlite3.Connection = sqlite3.connect(database_path)
    stamp.execute("PRAGMA user_version = 0")
    stamp.commit()
    stamp.close()
    before: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)

    await _open_and_close(connectors_dir=connectors_dir)

    assert _user_version(database_path=database_path) == 2
    assert dump_logical_state(database_path=database_path) == before
    assert len(_backups(connectors_dir=connectors_dir)) == 1


async def test_open_completes_and_upgrades_half_created_v1_file_at_version_zero(tmp_path: Path) -> None:
    """A file holding only provider_connections gets its missing v1 tables, then upgrades."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir(mode=0o700)
    database_path: Path = connectors_dir / "connectors.db"
    build_half_created_v1_database(database_path=database_path)

    await _open_and_close(connectors_dir=connectors_dir)

    assert _user_version(database_path=database_path) == 2
    reader: sqlite3.Connection = sqlite3.connect(database_path)
    try:
        table_names: set[str] = {
            row[0] for row in reader.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        reader.close()
    assert set(V1_TABLE_NAMES) <= table_names
    assert _backups(connectors_dir=connectors_dir) == []


async def test_upgraded_database_has_same_structure_as_fresh_v2_database_when_compared_table_by_table(
    tmp_path: Path,
) -> None:
    """The rebuild route and the fresh-create route end in the same table structure."""
    upgraded_root: Path = tmp_path / "upgraded"
    upgraded_root.mkdir()
    upgraded_dir: Path = _new_v1_directory(tmp_path=upgraded_root)
    fresh_dir: Path = tmp_path / "fresh"
    await _open_and_close(connectors_dir=upgraded_dir)
    await _open_and_close(connectors_dir=fresh_dir)

    assert _structure(database_path=upgraded_dir / "connectors.db") == _structure(
        database_path=fresh_dir / "connectors.db"
    )


async def test_two_processes_upgrade_once_and_leave_one_backup_when_opening_a_v1_database_together(
    tmp_path: Path,
) -> None:
    """Two real processes race the first open; the recovery lock makes the upgrade happen once."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path)
    database_path: Path = connectors_dir / "connectors.db"

    first = await _launch_repository_opener(connectors_dir=connectors_dir)
    second = await _launch_repository_opener(connectors_dir=connectors_dir)
    outcomes = await asyncio.gather(_read_open_result(process=first), _read_open_result(process=second))

    for return_code, _stdout, stderr in outcomes:
        assert return_code == 0, stderr.decode()
    assert _user_version(database_path=database_path) == 2
    assert len(_backups(connectors_dir=connectors_dir)) == 1


async def test_failed_upgrade_leaves_v1_database_logically_identical_and_keeps_backup_when_a_table_is_obstructed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A pre-existing provider_credentials_v2 table fails the rebuild; the v1 file is rolled back intact."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path)
    database_path: Path = connectors_dir / "connectors.db"
    obstruction: sqlite3.Connection = sqlite3.connect(database_path)
    obstruction.execute("CREATE TABLE provider_credentials_v2 (obstruction TEXT)")
    obstruction.commit()
    dump_before: list[str] = list(obstruction.iterdump())
    obstruction.close()

    with caplog.at_level(logging.INFO, logger="src.connectors"):
        with pytest.raises(ConnectorConfigError, match="schema_migration_failed"):
            await _open_and_close(connectors_dir=connectors_dir)

    warning_messages: list[str] = [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert len(warning_messages) == 1 and "provider_credentials_v2" in warning_messages[0]
    assert not [record for record in caplog.records if record.levelno == logging.INFO]
    reader: sqlite3.Connection = sqlite3.connect(database_path)
    try:
        assert list(reader.iterdump()) == dump_before
        assert reader.execute("PRAGMA user_version").fetchone() == (1,)
    finally:
        reader.close()
    assert len(_backups(connectors_dir=connectors_dir)) == 1


async def test_failed_upgrade_raises_schema_migration_failed_and_retry_succeeds_when_obstruction_is_removed(
    tmp_path: Path,
) -> None:
    """After the obstruction is dropped the same file upgrades with every row intact."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=_NON_LEGACY_KINDS)
    database_path: Path = connectors_dir / "connectors.db"
    before: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)
    obstruction: sqlite3.Connection = sqlite3.connect(database_path)
    obstruction.execute("CREATE TABLE provider_connections_v2 (obstruction TEXT)")
    obstruction.commit()
    obstruction.close()
    with pytest.raises(ConnectorConfigError) as failure:
        await _open_and_close(connectors_dir=connectors_dir)
    assert failure.value.error_code == "schema_migration_failed"
    obstruction = sqlite3.connect(database_path)
    obstruction.execute("DROP TABLE provider_connections_v2")
    obstruction.commit()
    obstruction.close()

    await _open_and_close(connectors_dir=connectors_dir)

    assert _user_version(database_path=database_path) == 2
    assert dump_logical_state(database_path=database_path) == before


async def test_backup_is_private_complete_v1_copy_when_database_has_rows(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The backup is a 0600 v1 database equal to the file before the upgrade, and one INFO line names it."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path)
    database_path: Path = connectors_dir / "connectors.db"
    before: dict[str, list[tuple[object, ...]]] = dump_logical_state(database_path=database_path)

    with caplog.at_level(logging.INFO, logger="src.connectors"):
        await _open_and_close(connectors_dir=connectors_dir)

    (backup_path,) = _backups(connectors_dir=connectors_dir)
    upgrade_lines: list[logging.LogRecord] = [
        record for record in caplog.records if str(backup_path) in record.getMessage()
    ]
    assert [record.levelno for record in upgrade_lines] == [logging.INFO]
    assert _BACKUP_NAME_PATTERN.match(backup_path.name)
    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    assert _user_version(database_path=backup_path) == 1
    assert dump_logical_state(database_path=backup_path) == before


async def test_no_backup_is_made_when_v1_database_has_no_rows(tmp_path: Path) -> None:
    """An empty v1 file upgrades without a backup."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=())

    await _open_and_close(connectors_dir=connectors_dir)

    assert _user_version(database_path=connectors_dir / "connectors.db") == 2
    assert _backups(connectors_dir=connectors_dir) == []


def test_backup_helper_raises_schema_backup_failed_when_target_name_already_exists(tmp_path: Path) -> None:
    """O_EXCL means a same-named backup is never overwritten; the failure is typed."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path)
    fixed_now: datetime = datetime(2026, 5, 6, 7, 8, 9, 123456, tzinfo=timezone.utc)
    source: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    try:
        first_backup: Path = ConnectorDatabaseBackup.create_before_v2_migration(
            connection=source, connectors_dir=connectors_dir, now=fixed_now
        )
        assert first_backup.name == "connectors.db.pre-v2-20260506T070809123456Z"
        first_bytes: bytes = first_backup.read_bytes()
        with pytest.raises(ConnectorConfigError) as failure:
            ConnectorDatabaseBackup.create_before_v2_migration(
                connection=source, connectors_dir=connectors_dir, now=fixed_now
            )
    finally:
        source.close()
    assert failure.value.error_code == "schema_backup_failed"
    assert first_backup.read_bytes() == first_bytes


def test_read_only_snapshot_reads_v1_database_without_changing_it_when_not_yet_upgraded(
    tmp_path: Path,
) -> None:
    """The tool-snapshot path tolerates a v1 file and never migrates or rewrites it."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=_NON_LEGACY_KINDS)
    database_path: Path = connectors_dir / "connectors.db"
    digest_before: str = hashlib.sha256(database_path.read_bytes()).hexdigest()

    snapshot = ConnectorMetadataRepository(connectors_dir=connectors_dir).read_active_snapshot_sync()

    assert {pair.binding.connector_id for pair in snapshot.bindings} == {
        "my_mcp",
        "token_mcp",
        "stdio_mcp",
        "gmail",
    }
    assert hashlib.sha256(database_path.read_bytes()).hexdigest() == digest_before
    assert _user_version(database_path=database_path) == 1
    assert _backups(connectors_dir=connectors_dir) == []


async def test_old_process_compare_and_swap_commits_when_new_process_upgraded_the_file_in_between(
    tmp_path: Path,
) -> None:
    """A v1-shaped refresh CAS from an already-open older connection still commits after the upgrade."""
    connectors_dir: Path = _new_v1_directory(tmp_path=tmp_path, kinds=(V1RowKind.CONNECTED_OAUTH_MCP,))
    database_path: Path = connectors_dir / "connectors.db"
    identity = fixture_for(kind=V1RowKind.CONNECTED_OAUTH_MCP)
    older_process: sqlite3.Connection = sqlite3.connect(database_path, isolation_level=None, timeout=5.0)
    assert older_process.execute("PRAGMA user_version").fetchone() == (1,)

    await _open_and_close(connectors_dir=connectors_dir)

    older_process.execute("BEGIN IMMEDIATE")
    updated = older_process.execute(
        "UPDATE provider_connections SET credential_version = credential_version + 1 "
        "WHERE connection_id = ? AND status = 'connected' AND security_version = ? AND credential_version = ?",
        (identity.connection_id, FIXTURE_SECURITY_VERSION, FIXTURE_CREDENTIAL_VERSION),
    )
    assert updated.rowcount == 1
    older_process.execute(
        "UPDATE provider_credentials SET credential_version = ?, refresh_token = 'rotated-refresh-token' "
        "WHERE connection_id = ?",
        (FIXTURE_CREDENTIAL_VERSION + 1, identity.connection_id),
    )
    older_process.execute("COMMIT")
    older_process.close()

    reader: sqlite3.Connection = sqlite3.connect(database_path)
    try:
        assert reader.execute("SELECT refresh_token FROM provider_credentials").fetchone() == (
            "rotated-refresh-token",
        )
    finally:
        reader.close()


async def test_signed_in_oauth_server_runs_read_tool_after_upgrade_without_login(tmp_path: Path) -> None:
    """An account signed in before the upgrade lists and runs a tool afterwards, with its stored token."""
    identity = fixture_for(kind=V1RowKind.CONNECTED_OAUTH_MCP)
    assert identity.access_token is not None
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir(mode=0o700)
    async with McpConformanceServer(oauth=True) as conformance_server:
        authorization_server = conformance_server.authorization_server
        assert authorization_server is not None
        authorization_server.access_tokens[identity.access_token] = AccessToken(
            token=identity.access_token, client_id="fixture-client-id", scopes=["items.write"]
        )
        build_v1_database(
            database_path=connectors_dir / "connectors.db",
            kinds=(V1RowKind.CONNECTED_OAUTH_MCP,),
            server_url=conformance_server.url,
        )
        service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            await service.refresh_actions(connector_id="my_mcp")
            result: ConnectorActionResultDAO = await service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="my_mcp",
                    action_id="sample_read_item",
                    tool_call_id="call-after-upgrade",
                    arguments={"item_id": "item-42"},
                ),
                gate_holder=ConfirmationGateHolder(),
            )
        finally:
            await service.close()

        assert "item-42" in str(result)
        assert conformance_server.observed_authorization[-1] == f"Bearer {identity.access_token}"
        assert authorization_server.issued_access_tokens == []
    assert _user_version(database_path=connectors_dir / "connectors.db") == 2


def _v2_records(*, connection_id: str, connector_id: str, **connection_fields: object):
    """Build a matching v2 connection, binding and timestamps for repository round trips."""
    created_at: datetime = datetime.now(timezone.utc)
    connection: ProviderConnectionDAO = ProviderConnectionDAO(
        connection_id=connection_id,
        provider_key=connector_id,
        account_label=connector_id,
        created_at=created_at,
        updated_at=created_at,
        **connection_fields,  # type: ignore[arg-type]
    )
    binding: ConnectorBindingDAO = ConnectorBindingDAO(
        connector_id=connector_id,
        connection_id=connection_id,
        transport_mode=ConnectorTransportMode.NATIVE,
        created_at=created_at,
        updated_at=created_at,
    )
    return connection, binding


async def test_connection_with_none_method_and_empty_credential_round_trips_when_database_is_v2(
    tmp_path: Path,
) -> None:
    """none/connected and needs_login rows with an empty credential are stored and read back."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=tmp_path / "c")
    await repository.open()
    try:
        for connector_id, auth_method, status in (
            ("open_server", ConnectorAuthMethod.NONE, ConnectorStatus.CONNECTED),
            ("pending_server", ConnectorAuthMethod.OAUTH_MCP, ConnectorStatus.NEEDS_LOGIN),
        ):
            connection, binding = _v2_records(
                connection_id=str(uuid4()),
                connector_id=connector_id,
                auth_method=auth_method,
                status=status,
            )
            empty_credential: ProviderCredentialDAO = ProviderCredentialDAO.empty(credential_version=1)
            assert empty_credential.is_empty
            status_dao: ConnectionStatusDAO = await repository.commit_connection_atomic(
                connection=connection,
                credential=empty_credential,
                binding=binding,
                expected_connection_id=None,
                expected_security_version=None,
                expected_credential_version=None,
            )
            assert status_dao.status == status.value
            stored = await repository.find_connection_and_credential_atomic(
                connection_id=connection.connection_id
            )
            assert stored is not None
            stored_connection, stored_credential = stored[0], stored[1]
            assert stored_connection is not None
            assert stored_connection.auth_method is auth_method
            assert stored_connection.status is status
            assert stored_credential is not None and stored_credential.is_empty
    finally:
        await repository.close()
    assert (
        ConnectionStatusDAO(connector_id="x", provider_key="x", status="needs_login").status == "needs_login"
    )


async def test_commit_rejects_connected_oauth_connection_when_credential_is_empty(tmp_path: Path) -> None:
    """A signed-in OAuth or token connection must carry a secret; nothing is written otherwise."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=tmp_path / "c")
    await repository.open()
    try:
        for auth_method in (ConnectorAuthMethod.OAUTH_MCP, ConnectorAuthMethod.API_TOKEN):
            connection, binding = _v2_records(
                connection_id=str(uuid4()),
                connector_id="signed_in",
                auth_method=auth_method,
                status=ConnectorStatus.CONNECTED,
            )
            with pytest.raises(ConnectorConfigError) as rejection:
                await repository.commit_connection_atomic(
                    connection=connection,
                    credential=ProviderCredentialDAO.empty(credential_version=1),
                    binding=binding,
                    expected_connection_id=None,
                    expected_security_version=None,
                    expected_credential_version=None,
                )
            assert rejection.value.error_code == "connected_connection_needs_credential"
        assert await repository.find_binding(connector_id="signed_in") is None
    finally:
        await repository.close()


def test_secret_redactor_accepts_empty_credential_when_operation_redactor_is_built() -> None:
    """Zero secrets is a valid redactor input and redacts nothing."""
    redactor: SecretRedactor = SecretRedactor(
        credentials=(ProviderCredentialDAO.empty(credential_version=1),)
    )

    assert redactor.redact_text(text="plain text stays") == "plain text stays"
