"""Cross-process connector database recovery and safety contracts."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from src.connectors.dao import (
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
)
from src.connectors.errors import ConnectorConfigError, ConnectorSecurityError
from src.connectors.repository import ConnectorMetadataRepository

_REPO_ROOT: Path = Path(__file__).resolve().parents[2]
_PROCESS_HELPER: Path = Path(__file__).with_name("_lock_holder_process.py")


async def _launch_repository_opener(*, connectors_dir: Path) -> asyncio.subprocess.Process:
    """Launch a child process that opens one repository in a shared directory."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        str(_PROCESS_HELPER),
        "--mode",
        "open",
        "--connectors-dir",
        str(connectors_dir),
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def _read_open_result(*, process: asyncio.subprocess.Process) -> tuple[int, bytes, bytes]:
    """Join one child under a strict deadline and return its captured outcome."""
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20.0)
        return process.returncode or 0, stdout, stderr
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _launch_write_lock_holder(*, connectors_dir: Path) -> asyncio.subprocess.Process:
    """Launch a child holding a real SQLite write lock until released."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        str(_PROCESS_HELPER),
        "--mode",
        "hold-write",
        "--connectors-dir",
        str(connectors_dir),
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def test_cross_process_corrupt_db_quarantine_and_zero_mutation_future_guard(
    tmp_path: Path,
) -> None:
    """Quarantine one corrupt DB exactly once and preserve future-version bytes."""
    connectors_dir: Path = tmp_path / "corrupt"
    connectors_dir.mkdir(mode=0o700)
    database_path: Path = connectors_dir / "connectors.db"
    database_path.write_bytes(b"this is not sqlite")

    first_process: asyncio.subprocess.Process = await _launch_repository_opener(connectors_dir=connectors_dir)
    second_process: asyncio.subprocess.Process = await _launch_repository_opener(
        connectors_dir=connectors_dir
    )
    child_outcomes: tuple[tuple[int, bytes, bytes], ...] = tuple(
        await asyncio.gather(
            _read_open_result(process=first_process),
            _read_open_result(process=second_process),
        )
    )
    assert [outcome[0] for outcome in child_outcomes] == [0, 0]
    quarantine_files: list[Path] = list(connectors_dir.glob("connectors.db.corrupt-*"))
    assert len(quarantine_files) == 1
    assert quarantine_files[0].read_bytes() == b"this is not sqlite"
    assert stat.S_IMODE(connectors_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(database_path.stat().st_mode) == 0o600

    busy_dir: Path = tmp_path / "busy"
    busy_dir.mkdir(mode=0o700)
    busy_path: Path = busy_dir / "connectors.db"
    busy_database: sqlite3.Connection = sqlite3.connect(busy_path)
    busy_database.execute("PRAGMA journal_mode=DELETE")
    busy_database.execute("CREATE TABLE existing_data (value TEXT)")
    busy_database.execute("PRAGMA user_version=0")
    busy_database.commit()
    busy_database.close()
    busy_process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(_PROCESS_HELPER),
        "--mode",
        "hold-write",
        "--connectors-dir",
        str(busy_dir),
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(busy_process.stdout.readline(), timeout=10.0) == b"locked\n"  # type: ignore[union-attr]
        busy_repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=busy_dir)
        with pytest.raises(sqlite3.OperationalError):
            await busy_repository.open()
        assert busy_path.exists()
        assert not tuple(busy_dir.glob("connectors.db.corrupt-*"))
    finally:
        if busy_process.returncode is None:
            busy_process.stdin.write(b"release\n")  # type: ignore[union-attr]
            await busy_process.stdin.drain()  # type: ignore[union-attr]
            assert await asyncio.wait_for(busy_process.wait(), timeout=10.0) == 0

    symlink_dir: Path = tmp_path / "symlink"
    symlink_dir.mkdir(mode=0o700)
    symlink_target: Path = tmp_path / "untouched.sqlite"
    symlink_target.write_bytes(b"target bytes")
    (symlink_dir / "connectors.db").symlink_to(symlink_target)
    symlink_repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=symlink_dir)
    with pytest.raises(ConnectorSecurityError):
        await symlink_repository.open()
    assert symlink_target.read_bytes() == b"target bytes"
    assert not tuple(symlink_dir.glob("connectors.db.corrupt-*"))

    future_dir: Path = tmp_path / "future"
    future_dir.mkdir(mode=0o750)
    future_path: Path = future_dir / "connectors.db"
    future_connection: sqlite3.Connection = sqlite3.connect(future_path)
    future_connection.execute("PRAGMA journal_mode=DELETE")
    future_connection.execute("PRAGMA user_version=2")
    future_connection.execute("CREATE TABLE future_table (value TEXT)")
    future_connection.commit()
    future_connection.close()
    os.chmod(future_path, 0o640)
    future_bytes: bytes = future_path.read_bytes()
    future_digest: str = hashlib.sha256(future_bytes).hexdigest()
    future_repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=future_dir)
    with pytest.raises(ConnectorConfigError, match="unsupported_schema_version"):
        await future_repository.open()
    assert hashlib.sha256(future_path.read_bytes()).hexdigest() == future_digest
    assert future_path.read_bytes() == future_bytes
    assert not (future_dir / "connectors.db-wal").exists()
    assert stat.S_IMODE(future_path.stat().st_mode) == 0o640
    assert stat.S_IMODE(future_dir.stat().st_mode) == 0o750
    check_connection: sqlite3.Connection = sqlite3.connect(future_path)
    try:
        assert check_connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert check_connection.execute("PRAGMA user_version").fetchone() == (2,)
    finally:
        check_connection.close()

    if os.geteuid() != 0:
        permission_dir: Path = tmp_path / "permission"
        permission_dir.mkdir(mode=0o700)
        permission_path: Path = permission_dir / "connectors.db"
        permission_path.write_bytes(b"not sqlite")
        permission_dir.chmod(0)
        permission_repository: ConnectorMetadataRepository = ConnectorMetadataRepository(
            connectors_dir=permission_dir
        )
        with pytest.raises(PermissionError):
            await permission_repository.open()
        assert permission_path.exists()
        assert not tuple(permission_dir.glob("connectors.db.corrupt-*"))


async def test_cancelled_database_write_settles_failure_before_reraising(
    tmp_path: Path,
) -> None:
    """Settle a cancelled worker transaction and retain cancellation over a SQL failure."""
    connectors_dir: Path = tmp_path / "connectors"
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    await repository.open()
    database_setup: sqlite3.Connection = sqlite3.connect(repository.db_path)
    database_setup.execute(
        "CREATE TRIGGER reject_binding BEFORE INSERT ON connector_bindings "
        "BEGIN SELECT RAISE(ABORT, 'binding rejected'); END"
    )
    database_setup.commit()
    database_setup.close()

    blocking_process: asyncio.subprocess.Process = await _launch_write_lock_holder(
        connectors_dir=connectors_dir
    )
    try:
        assert await asyncio.wait_for(blocking_process.stdout.readline(), timeout=10.0) == b"locked\n"  # type: ignore[union-attr]
        created_at: datetime = datetime.now(timezone.utc)
        connection_id: str = str(uuid4())
        provider_connection: ProviderConnectionDAO = ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="test_provider",
            account_label="Test account",
            auth_method=ConnectorAuthMethod.OAUTH_PKCE,
            status=ConnectorStatus.CONNECTED,
            created_at=created_at,
            updated_at=created_at,
        )
        provider_credential: ProviderCredentialDAO = ProviderCredentialDAO(access_token="access-secret")
        connector_binding: ConnectorBindingDAO = ConnectorBindingDAO(
            connector_id="test_connector",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            created_at=created_at,
            updated_at=created_at,
        )
        write_started: asyncio.Event = asyncio.Event()

        async def commit_connection() -> object:
            """Submit one atomic write before the caller requests cancellation."""
            write_started.set()
            return await repository.commit_connection_atomic(
                connection=provider_connection,
                credential=provider_credential,
                binding=connector_binding,
                expected_connection_id=None,
                expected_security_version=None,
                expected_credential_version=None,
            )

        write_task: asyncio.Task[object] = asyncio.create_task(commit_connection())
        await write_started.wait()
        write_task.cancel()
        if blocking_process.stdin is not None:
            blocking_process.stdin.write(b"release\n")
            await blocking_process.stdin.drain()
        assert await asyncio.wait_for(blocking_process.wait(), timeout=10.0) == 0
        with pytest.raises(asyncio.CancelledError):
            await write_task

        persisted_connection: sqlite3.Connection = sqlite3.connect(repository.db_path)
        try:
            assert persisted_connection.execute("SELECT COUNT(*) FROM provider_connections").fetchone() == (
                0,
            )
            assert persisted_connection.execute("SELECT COUNT(*) FROM provider_credentials").fetchone() == (
                0,
            )
            assert persisted_connection.execute("SELECT COUNT(*) FROM connector_bindings").fetchone() == (0,)
        finally:
            persisted_connection.close()
    finally:
        if blocking_process.returncode is None:
            if blocking_process.stdin is not None:
                blocking_process.stdin.write(b"release\n")
                await blocking_process.stdin.drain()
            await asyncio.wait_for(blocking_process.wait(), timeout=10.0)
        await repository.close()
