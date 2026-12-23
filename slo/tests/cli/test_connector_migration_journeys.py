"""CLI journeys for the schema v1 -> v2 connector database upgrade (spec 121 slice 1)."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.cli.app import app as cli_app
from tests.connectors._v1_fixture_databases import (
    FIXTURE_CREDENTIAL_VERSION,
    FIXTURE_SECURITY_VERSION,
    V1RowKind,
    build_v1_database,
    dump_logical_state,
    fixture_for,
)

_KINDS: tuple[V1RowKind, ...] = (V1RowKind.CONNECTED_OAUTH_MCP, V1RowKind.GMAIL)


def _prepare_v1_directory(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, journal_mode: str = "WAL"
) -> Path:
    """Create a private connectors directory with a v1 database and point the CLI at it."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir(mode=0o700)
    build_v1_database(database_path=connectors_dir / "connectors.db", kinds=_KINDS, journal_mode=journal_mode)
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    return connectors_dir


def _user_version(*, database_path: Path) -> int:
    """Read user_version through a read-only connection."""
    database: sqlite3.Connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    try:
        return int(database.execute("PRAGMA user_version").fetchone()[0])
    finally:
        database.close()


def test_policy_list_upgrades_v1_database_and_keeps_signed_in_server_when_first_opened_read_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`slo connector policy list` upgrades the file; the signed-in server needs no login afterwards."""
    connectors_dir: Path = _prepare_v1_directory(tmp_path=tmp_path, monkeypatch=monkeypatch)
    database_path: Path = connectors_dir / "connectors.db"
    before = dump_logical_state(database_path=database_path)
    identity = fixture_for(kind=V1RowKind.CONNECTED_OAUTH_MCP)

    listing = CliRunner().invoke(app=cli_app, args=["connector", "policy", "list"])

    assert listing.exit_code == 0, listing.output
    assert "my_mcp\tsample_read_item\tallow" in listing.output
    assert "gmail\tsample_read_item\tallow" in listing.output
    assert _user_version(database_path=database_path) == 2
    assert dump_logical_state(database_path=database_path) == before
    backups: list[Path] = sorted(connectors_dir.glob("connectors.db.pre-v2-*"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    reader: sqlite3.Connection = sqlite3.connect(database_path)
    try:
        assert reader.execute(
            "SELECT status, security_version, credential_version FROM provider_connections "
            "WHERE connection_id = ?",
            (identity.connection_id,),
        ).fetchone() == ("connected", FIXTURE_SECURITY_VERSION, FIXTURE_CREDENTIAL_VERSION)
        assert reader.execute(
            "SELECT access_token, refresh_token FROM provider_credentials WHERE connection_id = ?",
            (identity.connection_id,),
        ).fetchone() == (identity.access_token, identity.refresh_token)
    finally:
        reader.close()

    status = CliRunner().invoke(app=cli_app, args=["connector", "status", "my_mcp"])

    assert status.exit_code == 0, status.output
    assert "connected" in status.output
    assert "not_connected" not in status.output
    assert identity.access_token is not None
    assert identity.access_token not in listing.output + status.output


def test_connector_status_reads_v1_database_without_upgrading_it_when_command_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`slo connector status` tolerates a v1 file and leaves its bytes alone."""
    connectors_dir: Path = _prepare_v1_directory(tmp_path=tmp_path, monkeypatch=monkeypatch)
    database_path: Path = connectors_dir / "connectors.db"
    digest_before: str = hashlib.sha256(database_path.read_bytes()).hexdigest()

    status = CliRunner().invoke(app=cli_app, args=["connector", "status", "my_mcp"])

    assert status.exit_code == 0, status.output
    assert "connected" in status.output
    assert hashlib.sha256(database_path.read_bytes()).hexdigest() == digest_before
    assert _user_version(database_path=database_path) == 1
    assert list(connectors_dir.glob("connectors.db.pre-v2-*")) == []


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_cli_exits_2_and_leaves_file_untouched_when_database_is_from_newer_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, journal_mode: str
) -> None:
    """A user_version 3 file is refused with exit 2; bytes and modes stay and no -wal/-shm is left."""
    connectors_dir: Path = _prepare_v1_directory(
        tmp_path=tmp_path, monkeypatch=monkeypatch, journal_mode=journal_mode
    )
    database_path: Path = connectors_dir / "connectors.db"
    stamping: sqlite3.Connection = sqlite3.connect(database_path)
    stamping.execute("PRAGMA user_version = 3")
    stamping.commit()
    stamping.close()
    os.chmod(database_path, 0o640)
    os.chmod(connectors_dir, 0o750)
    digest_before: str = hashlib.sha256(database_path.read_bytes()).hexdigest()

    result = CliRunner().invoke(app=cli_app, args=["connector", "policy", "list"])

    assert result.exit_code == 2, result.output
    assert "connector error: unsupported_schema_version" in result.output
    assert hashlib.sha256(database_path.read_bytes()).hexdigest() == digest_before
    assert stat.S_IMODE(database_path.stat().st_mode) == 0o640
    assert stat.S_IMODE(connectors_dir.stat().st_mode) == 0o750
    assert not (connectors_dir / "connectors.db-wal").exists()
    assert not (connectors_dir / "connectors.db-shm").exists()
    assert list(connectors_dir.glob("connectors.db.pre-v2-*")) == []


def test_cli_exits_2_with_schema_migration_failed_and_keeps_v1_when_upgrade_is_obstructed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An obstructed upgrade exits 2 with the typed code and leaves a logically identical v1 file."""
    connectors_dir: Path = _prepare_v1_directory(tmp_path=tmp_path, monkeypatch=monkeypatch)
    database_path: Path = connectors_dir / "connectors.db"
    obstruction: sqlite3.Connection = sqlite3.connect(database_path)
    obstruction.execute("CREATE TABLE provider_credentials_v2 (obstruction TEXT)")
    obstruction.commit()
    dump_before: list[str] = list(obstruction.iterdump())
    obstruction.close()

    result = CliRunner().invoke(app=cli_app, args=["connector", "policy", "list"])

    assert result.exit_code == 2, result.output
    assert "connector error: schema_migration_failed" in result.output
    reader: sqlite3.Connection = sqlite3.connect(database_path)
    try:
        assert list(reader.iterdump()) == dump_before
        assert reader.execute("PRAGMA user_version").fetchone() == (1,)
    finally:
        reader.close()
    assert len(list(connectors_dir.glob("connectors.db.pre-v2-*"))) == 1
