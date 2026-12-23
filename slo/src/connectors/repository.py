"""Sole SQLite owner for connector metadata, credentials, policy and audit records."""

from __future__ import annotations

import asyncio
import copy
import fcntl
import json
import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Optional, TypeVar
from urllib.parse import quote
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from config.cfg import SLO_HOME as _CFG_SLO_HOME
from config.cfg import cfg as _cfg
from src.connectors.dao import (
    ActionAuditEntryDAO,
    ActionPolicyDAO,
    ActionPolicyMode,
    ActiveBindingSnapshotDAO,
    ActiveConnectorSnapshotDAO,
    AuthorizationSnapshotFactsDAO,
    BindingInspectionDAO,
    ConnectionStatusDAO,
    ConnectorActionClass,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    ensure_connector_config_free_of_secrets,
)
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorNotConnectedError,
    ConnectorStaleAuthorizationError,
    ConnectorSecurityError,
)
from src.connectors.database_backup import ConnectorDatabaseBackup
from src.connectors.schema import (
    SCHEMA_VERSION,
    complete_v1_tables,
    has_connector_rows,
    migrate,
    needs_v1_to_v2_upgrade,
    read_user_version,
)

_T = TypeVar("_T")
_LOGGER: logging.Logger = logging.getLogger(__name__)
_BUSY_TIMEOUT_SECONDS: float = 5.0
_BUSY_TIMEOUT_MS: int = 5000
_RECOVERY_LOCK_POLL_SECONDS: float = 0.01


class _CorruptConnectorDatabaseError(sqlite3.DatabaseError):
    """Distinguish failed SQLite integrity probes from operational lock failures."""


class BindingPairQueryDAO(BaseModel):
    """Filters for one read-only binding + connection join (repository-private)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    require_connected: bool = Field(description="Keep only provider_connections.status = 'connected'.")
    require_enabled: bool = Field(description="Keep only connector_bindings.enabled = 1.")
    adapter_ref: Optional[str] = Field(default=None, description="Keep only this adapter reference.")
    connector_id: Optional[str] = Field(default=None, description="Keep only this connector id.")


class ConnectorMetadataRepository:
    """Own ``connectors.db`` and serialize all SQLite work on one dedicated thread."""

    def __init__(self, *, connectors_dir: Optional[Path] = None) -> None:
        """Bind the connector directory without touching the filesystem.

        Args:
            connectors_dir (Optional[Path]): Explicit connector data directory. Defaults to configured SLO path.
        """
        configured_connectors_dir: Optional[str] = _cfg("SLO_CONNECTORS_DIR")
        resolved_connectors_dir: Path = connectors_dir or (
            Path(configured_connectors_dir) if configured_connectors_dir else _CFG_SLO_HOME / "connectors"
        )
        self._connectors_dir: Path = resolved_connectors_dir
        self._db_path: Path = resolved_connectors_dir / "connectors.db"
        self._connection: Optional[sqlite3.Connection] = None
        self._worker: Optional[ThreadPoolExecutor] = None
        self._lifecycle_lock: asyncio.Lock = asyncio.Lock()
        self._connection_lock: threading.Lock = threading.Lock()

    @property
    def connectors_dir(self) -> Path:
        """Return the directory that owns connector metadata, locks and sessions."""
        return self._connectors_dir

    @property
    def db_path(self) -> Path:
        """Return the SQLite database path without creating it."""
        return self._db_path

    async def open(self) -> None:
        """Open and migrate the private database after serialized cross-process recovery.

        Raises:
            ConnectorConfigError: The database schema is from a future unsupported version.
            ConnectorSecurityError: A database, sidecar, parent or recovery lock is unsafe.
            OSError: Directory permissions or file operations are denied.
            sqlite3.DatabaseError: The database is locked or cannot be read after one recovery attempt.
            asyncio.CancelledError: Startup was cancelled after worker settlement and cleanup.
        """
        async with self._lifecycle_lock:
            if self._connection is not None:
                return
            worker: ThreadPoolExecutor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="connector-repository"
            )
            self._worker = worker
            event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
            open_future: asyncio.Future[sqlite3.Connection] = event_loop.run_in_executor(
                worker, self._open_sync
            )
            try:
                self._connection = await asyncio.shield(open_future)
            except asyncio.CancelledError:
                opened_connection: Optional[sqlite3.Connection] = None
                try:
                    opened_connection = await self._settle_open_future(open_future=open_future)
                except BaseException:
                    pass
                if opened_connection is not None:
                    await asyncio.to_thread(opened_connection.close)
                await asyncio.to_thread(worker.shutdown, wait=True)
                self._worker = None
                raise
            except BaseException:
                await asyncio.to_thread(worker.shutdown, wait=True)
                self._worker = None
                raise

    async def close(self) -> None:
        """Drain submitted database work, close the connection and retire its worker.

        Raises:
            asyncio.CancelledError: Cancellation is re-raised after connection cleanup settles.
        """
        async with self._lifecycle_lock:
            connection: Optional[sqlite3.Connection] = self._connection
            worker: Optional[ThreadPoolExecutor] = self._worker
            if connection is None or worker is None:
                return
            event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
            close_future: asyncio.Future[None] = event_loop.run_in_executor(
                worker,
                partial(self._close_connection_sync, connection=connection),
            )
            was_cancelled: bool = False
            try:
                await asyncio.shield(close_future)
            except asyncio.CancelledError:
                was_cancelled = True
                await self._settle_void_future(operation_future=close_future)
            await asyncio.to_thread(worker.shutdown, wait=True)
            if was_cancelled:
                raise asyncio.CancelledError

    async def checkpoint_wal_full(self) -> None:
        """Run a FULL WAL checkpoint before durable local-session rollback deletion."""
        await self._execute_database_operation(
            operation=lambda connection: self._checkpoint_wal_full_sync(connection=connection)
        )

    async def find_by_provider_with_bindings(
        self, *, provider_key: str
    ) -> tuple[Optional[ProviderConnectionDAO], tuple[ConnectorBindingDAO, ...]]:
        """Read one provider connection and its connector bindings."""
        return await self._execute_database_operation(
            operation=partial(self._find_by_provider_with_bindings_sync, provider_key=provider_key)
        )

    async def find_by_provider_full(
        self, *, provider_key: str
    ) -> tuple[
        Optional[ProviderConnectionDAO], Optional[ProviderCredentialDAO], tuple[ConnectorBindingDAO, ...]
    ]:
        """Read provider connection, credential and bindings from one worker operation."""
        return await self._execute_database_operation(
            operation=partial(self._find_by_provider_full_sync, provider_key=provider_key)
        )

    async def find_connection_and_credential_atomic(
        self, *, connection_id: str
    ) -> tuple[Optional[ProviderConnectionDAO], Optional[ProviderCredentialDAO]]:
        """Read one connection and its credential as a paired generation."""
        return await self._execute_database_operation(
            operation=partial(self._find_connection_and_credential_sync, connection_id=connection_id)
        )

    async def find_binding(self, *, connector_id: str) -> Optional[ConnectorBindingDAO]:
        """Find one connector binding or return ``None`` when it is absent."""
        return await self._execute_database_operation(
            operation=partial(self._find_binding_sync, connector_id=connector_id)
        )

    async def find_credential(self, *, connection_id: str) -> Optional[ProviderCredentialDAO]:
        """Find one credential row by connection UUID."""
        return await self._execute_database_operation(
            operation=partial(self._find_credential_sync, connection_id=connection_id)
        )

    async def commit_connection_atomic(
        self,
        *,
        connection: ProviderConnectionDAO,
        credential: ProviderCredentialDAO,
        binding: ConnectorBindingDAO,
        expected_connection_id: Optional[str],
        expected_security_version: Optional[int],
        expected_credential_version: Optional[int],
    ) -> ConnectionStatusDAO:
        """Commit connection, matching credential and binding under one generation CAS."""
        self._ensure_credential_matches_connection(connection=connection, credential=credential)
        if binding.connection_id != connection.connection_id:
            raise ConnectorConfigError("binding_connection_mismatch")
        credential_snapshot: ProviderCredentialDAO = copy.deepcopy(credential)
        binding_snapshot: ConnectorBindingDAO = copy.deepcopy(binding)
        ensure_connector_config_free_of_secrets(config=binding_snapshot.config)
        return await self._execute_database_operation(
            operation=partial(
                self._commit_connection_atomic_sync,
                connection_dao=connection,
                credential_dao=credential_snapshot,
                binding_dao=binding_snapshot,
                expected_connection_id=expected_connection_id,
                expected_security_version=expected_security_version,
                expected_credential_version=expected_credential_version,
            )
        )

    async def upsert_binding_only(
        self, *, binding: ConnectorBindingDAO, expected_connection_security_version: int
    ) -> ConnectionStatusDAO:
        """Upsert one connector binding without changing provider credentials."""
        binding_snapshot: ConnectorBindingDAO = copy.deepcopy(binding)
        ensure_connector_config_free_of_secrets(config=binding_snapshot.config)
        return await self._execute_database_operation(
            operation=partial(
                self._upsert_binding_only_sync,
                binding_dao=binding_snapshot,
                expected_connection_security_version=expected_connection_security_version,
            )
        )

    async def delete_binding_only(self, *, connector_id: str, connection_id: str) -> bool:
        """Delete one binding and advance its provider connection security version."""
        return await self._execute_database_operation(
            operation=partial(
                self._delete_binding_only_sync,
                connector_id=connector_id,
                connection_id=connection_id,
            )
        )

    async def mark_connection_non_admitting(self, *, connection_id: str, error_code: str) -> bool:
        """Move an active connection to reauthentication-required and advance security version."""
        return await self._execute_database_operation(
            operation=partial(
                self._mark_connection_non_admitting_sync,
                connection_id=connection_id,
                error_code=error_code,
            )
        )

    async def delete_connection_cascade(self, *, connection_id: str) -> bool:
        """Delete one provider connection and rely on foreign-key cascades for credentials and bindings."""
        return await self._execute_database_operation(
            operation=partial(self._delete_connection_cascade_sync, connection_id=connection_id)
        )

    async def set_policy_atomic(
        self, *, connector_id: str, connection_id: str, action_id: str, mode: ActionPolicyMode
    ) -> ActionPolicyDAO:
        """Upsert one action policy and advance binding security version atomically."""
        return await self._execute_database_operation(
            operation=partial(
                self._set_policy_atomic_sync,
                connector_id=connector_id,
                connection_id=connection_id,
                action_id=action_id,
                mode=mode,
            )
        )

    async def list_policies(self, *, connector_id: Optional[str] = None) -> list[ActionPolicyDAO]:
        """List action policies deterministically for one connector or all connectors."""
        return await self._execute_database_operation(
            operation=partial(self._list_policies_sync, connector_id=connector_id)
        )

    async def commit_refresh_cas(
        self,
        *,
        connection_id: str,
        expected_security_version: int,
        expected_credential_version: int,
        credential: ProviderCredentialDAO,
        expires_at: Optional[datetime],
        granted_scopes: tuple[str, ...],
        account_subject: Optional[str],
        account_label: Optional[str],
        increment_security_version: bool,
    ) -> ProviderCredentialDAO:
        """Publish refreshed credentials only if both observed generations remain current."""
        credential_snapshot: ProviderCredentialDAO = copy.deepcopy(credential)
        return await self._execute_database_operation(
            operation=partial(
                self._commit_refresh_cas_sync,
                connection_id=connection_id,
                expected_security_version=expected_security_version,
                expected_credential_version=expected_credential_version,
                credential_dao=credential_snapshot,
                expires_at=expires_at,
                granted_scopes=granted_scopes,
                account_subject=account_subject,
                account_label=account_label,
                increment_security_version=increment_security_version,
            )
        )

    async def transition_reauth_required_cas(
        self,
        *,
        connection_id: str,
        expected_security_version: int,
        expected_credential_version: int,
        error_code: str,
    ) -> bool:
        """Mark a connection reauth-required only when its observed generations match."""
        return await self._execute_database_operation(
            operation=partial(
                self._transition_reauth_required_cas_sync,
                connection_id=connection_id,
                expected_security_version=expected_security_version,
                expected_credential_version=expected_credential_version,
                error_code=error_code,
            )
        )

    async def record_refresh_transport_error_cas(
        self,
        *,
        connection_id: str,
        expected_security_version: int,
        expected_credential_version: int,
        error_code: str,
    ) -> bool:
        """Record a safe refresh transport error without changing connection admission."""
        return await self._execute_database_operation(
            operation=partial(
                self._record_refresh_transport_error_cas_sync,
                connection_id=connection_id,
                expected_security_version=expected_security_version,
                expected_credential_version=expected_credential_version,
                error_code=error_code,
            )
        )

    async def find_authorization_snapshot(
        self, *, connector_id: str, action_id: str
    ) -> Optional[AuthorizationSnapshotFactsDAO]:
        """Read binding, connection, action declaration and policy rows in one SQLite snapshot."""
        return await self._execute_database_operation(
            operation=partial(
                self._find_authorization_snapshot_sync,
                connector_id=connector_id,
                action_id=action_id,
            )
        )

    async def record_audit(self, *, entry: ActionAuditEntryDAO) -> None:
        """Persist one already-redacted action audit record."""
        await self._execute_database_operation(operation=partial(self._record_audit_sync, audit_entry=entry))

    def read_active_snapshot_sync(self) -> ActiveConnectorSnapshotDAO:
        """Read active connector bindings without creating a missing database or reading credentials."""
        if not os.path.lexists(self._db_path):
            return ActiveConnectorSnapshotDAO()
        return self._read_active_snapshot_sync()

    async def list_binding_inspections(
        self, *, adapter_ref: Optional[str] = None, connector_id: Optional[str] = None
    ) -> list[BindingInspectionDAO]:
        """List binding + connection pairs of any status from a read-only connection, without secrets.

        The database must already exist: this never creates, migrates or opens it read-write, and it reads
        a v1 or v2 file alike.

        Args:
            adapter_ref (Optional[str]): Keep only bindings with this adapter reference.
            connector_id (Optional[str]): Keep only this connector id.

        Returns:
            list[BindingInspectionDAO]: Pairs sorted by connector id; each carries only whether its
                credential row is empty.
        """
        return await asyncio.to_thread(
            self._list_binding_inspections_sync, adapter_ref=adapter_ref, connector_id=connector_id
        )

    def find_adapter_ref_sync(self, *, connector_id: str) -> Optional[str]:
        """Read one custom adapter reference from a no-create, read-only connection."""
        if not os.path.lexists(self._db_path):
            return None
        database_connection: sqlite3.Connection = self._open_readonly_database()
        try:
            binding_row: Optional[sqlite3.Row] = database_connection.execute(
                "SELECT adapter_ref FROM connector_bindings WHERE connector_id = ?",
                (connector_id,),
            ).fetchone()
            return (
                str(binding_row["adapter_ref"])
                if binding_row is not None and binding_row["adapter_ref"]
                else None
            )
        finally:
            database_connection.close()

    def find_binding_config_sync(self, *, connector_id: str) -> dict[str, object]:
        """Read one binding's secret-free adapter config from a no-create, read-only connection."""
        if not os.path.lexists(self._db_path):
            return {}
        database_connection: sqlite3.Connection = self._open_readonly_database()
        try:
            binding_row: Optional[sqlite3.Row] = database_connection.execute(
                "SELECT config_json FROM connector_bindings WHERE connector_id = ?",
                (connector_id,),
            ).fetchone()
        finally:
            database_connection.close()
        if binding_row is None:
            return {}
        try:
            binding_config: object = json.loads(str(binding_row["config_json"]))
        except json.JSONDecodeError:
            raise ConnectorConfigError("corrupt_cached_metadata") from None
        if not isinstance(binding_config, dict):
            raise ConnectorConfigError("corrupt_cached_metadata")
        return binding_config

    async def _execute_database_operation(self, *, operation: Callable[..., _T]) -> _T:
        """Submit one SQLite operation and settle worker completion before returning or cancelling."""
        event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        async with self._lifecycle_lock:
            worker: Optional[ThreadPoolExecutor] = self._worker
            connection: Optional[sqlite3.Connection] = self._connection
            if connection is None or worker is None:
                raise RuntimeError("ConnectorMetadataRepository is not open")
            operation_future: asyncio.Future[_T] = event_loop.run_in_executor(
                worker,
                partial(
                    self._execute_with_connection_lock,
                    connection=connection,
                    operation=operation,
                ),
            )
        return await self._await_settled_database_operation(operation_future=operation_future)

    async def _await_settled_database_operation(self, *, operation_future: asyncio.Future[_T]) -> _T:
        """Shield a submitted operation and re-raise cancellation only after it settles."""
        try:
            return await asyncio.shield(operation_future)
        except asyncio.CancelledError:
            await self._settle_void_future(operation_future=operation_future)
            raise

    @staticmethod
    async def _settle_void_future(*, operation_future: asyncio.Future[_T]) -> None:
        """Join a worker future through cancellation and consume its settled outcome.

        A cancellation remains the caller-visible outcome even when the submitted
        SQLite operation also fails while settling. Calling ``result`` consumes
        that worker exception so it cannot become an unobserved-future warning.
        """
        while not operation_future.done():
            try:
                await asyncio.shield(operation_future)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        try:
            operation_future.result()
        except BaseException:
            return

    @staticmethod
    async def _settle_open_future(*, open_future: asyncio.Future[sqlite3.Connection]) -> sqlite3.Connection:
        """Retrieve a worker-opened SQLite connection after cancellation."""
        while not open_future.done():
            try:
                await asyncio.shield(open_future)
            except asyncio.CancelledError:
                continue
        return open_future.result()

    def _execute_with_connection_lock(
        self, *, connection: sqlite3.Connection, operation: Callable[..., _T]
    ) -> _T:
        """Run an admitted operation against its captured connection on the worker thread."""
        with self._connection_lock:
            return operation(connection=connection)

    def _close_connection_sync(self, *, connection: sqlite3.Connection) -> None:
        """Detach and close the repository connection after earlier worker work settles."""
        with self._connection_lock:
            if self._connection is connection:
                self._connection = None
            connection.close()

    def _open_sync(self) -> sqlite3.Connection:
        """Open a database under a real recovery flock and quarantine confirmed corruption."""
        self._ensure_connectors_directory_exists()
        recovery_lock_path: Path = self._db_path.with_name(f"{self._db_path.name}.recovery.lock")
        recovery_lock_fd: int = os.open(
            path=str(recovery_lock_path),
            flags=os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            mode=0o600,
        )
        try:
            if not stat.S_ISREG(os.fstat(recovery_lock_fd).st_mode):
                raise ConnectorSecurityError("unsafe_recovery_lock")
            os.fchmod(recovery_lock_fd, 0o600)
            self._acquire_recovery_lock(recovery_lock_fd=recovery_lock_fd)
            return self._open_database_with_recovery()
        finally:
            fcntl.flock(recovery_lock_fd, fcntl.LOCK_UN)
            os.close(recovery_lock_fd)

    def _ensure_connectors_directory_exists(self) -> None:
        """Create a missing connector directory and reject a linked root.

        Existing directory permissions are changed only after the database's user_version
        passes its future-schema guard, so an unsupported database remains untouched.
        """
        if not os.path.lexists(self._connectors_dir):
            self._connectors_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not stat.S_ISDIR(self._connectors_dir.lstat().st_mode):
            raise ConnectorSecurityError("unsafe_connectors_directory")

    @staticmethod
    def _acquire_recovery_lock(*, recovery_lock_fd: int) -> None:
        """Acquire a bounded cross-process recovery flock using nonblocking polling."""
        deadline: float = time.monotonic() + _BUSY_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(recovery_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise sqlite3.OperationalError("database is locked")
                time.sleep(_RECOVERY_LOCK_POLL_SECONDS)

    def _open_database_with_recovery(self) -> sqlite3.Connection:
        """Open, future-check, validate and configure SQLite, quarantining corruption once."""
        if not os.path.lexists(self._db_path):
            self._create_private_file(path=self._db_path)
        self._ensure_regular_database_files()
        for recovery_attempt in range(2):
            database_connection: sqlite3.Connection = sqlite3.connect(
                database=str(self._db_path),
                timeout=_BUSY_TIMEOUT_SECONDS,
                isolation_level=None,
            )
            try:
                self._ensure_supported_schema_version(connection=database_connection)
                database_connection.row_factory = sqlite3.Row
                self._check_database_integrity(connection=database_connection)
                self._apply_private_file_modes()
                self._configure_connection(connection=database_connection)
                backup_path: Optional[Path] = self._back_up_before_migration(connection=database_connection)
                migrate(connection=database_connection)
                if backup_path is not None:
                    _LOGGER.info("connectors.db upgraded to schema v2; pre-v2 backup at %s", backup_path)
                return database_connection
            except ConnectorConfigError:
                database_connection.close()
                raise
            except BaseException as error:
                database_connection.close()
                if not self._is_corrupt_database_error(error) or recovery_attempt:
                    raise
                self._set_corrupt_database_files_aside()
                self._create_private_file(path=self._db_path)
        raise RuntimeError("Connector database recovery did not produce an open connection")

    def _back_up_before_migration(self, *, connection: sqlite3.Connection) -> Optional[Path]:
        """Copy a v1 database that holds rows before the v1 -> v2 upgrade rewrites it.

        Does nothing unless the file needs the upgrade. A half-created version-0 file first gets its
        missing v1 tables, so the row check sees all five. No backup for an empty file.

        Returns:
            Optional[Path]: The backup file, or ``None`` when no backup was needed.
        """
        if not needs_v1_to_v2_upgrade(connection=connection):
            return None
        complete_v1_tables(connection=connection)
        if not has_connector_rows(connection=connection):
            return None
        return ConnectorDatabaseBackup.create_before_v2_migration(
            connection=connection, connectors_dir=self._connectors_dir
        )

    @staticmethod
    def _ensure_supported_schema_version(*, connection: sqlite3.Connection) -> None:
        """Reject a future user_version before any database or file mutation."""
        schema_version: int = read_user_version(connection=connection)
        if schema_version > SCHEMA_VERSION:
            raise ConnectorConfigError("unsupported_schema_version")

    @staticmethod
    def _check_database_integrity(*, connection: sqlite3.Connection) -> None:
        """Require SQLite quick_check to report one successful integrity result."""
        integrity_results: list[str] = [
            str(integrity_row[0]) for integrity_row in connection.execute("PRAGMA quick_check").fetchall()
        ]
        if integrity_results != ["ok"]:
            raise _CorruptConnectorDatabaseError("SQLite quick_check found corrupt connector data")

    def _apply_private_file_modes(self) -> None:
        """Enforce private connectors directory and database/WAL/SHM file modes."""
        os.chmod(self._connectors_dir, mode=0o700, follow_symlinks=False)
        for database_path in self._database_sidecar_paths():
            if not os.path.lexists(database_path):
                continue
            if not stat.S_ISREG(database_path.lstat().st_mode):
                raise ConnectorSecurityError("unsafe_database_file")
            os.chmod(database_path, mode=0o600, follow_symlinks=False)

    def _configure_connection(self, *, connection: sqlite3.Connection) -> None:
        """Enable WAL and the connector repository's bounded transaction settings."""
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")

    def _ensure_regular_database_files(self) -> None:
        """Reject symlink or non-regular database and SQLite sidecar paths."""
        for database_path in self._database_sidecar_paths():
            if not os.path.lexists(database_path):
                continue
            if not stat.S_ISREG(database_path.lstat().st_mode):
                raise ConnectorSecurityError("unsafe_database_file")

    def _create_private_file(self, *, path: Path) -> None:
        """Create a regular private file without following a symlink."""
        file_descriptor: int = os.open(
            path=str(path),
            flags=os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            mode=0o600,
        )
        os.close(file_descriptor)

    def _set_corrupt_database_files_aside(self) -> Path:
        """Preserve corrupt database and sidecars under one timestamped quarantine stem."""
        existing_database_files: list[Path] = [
            database_path
            for database_path in self._database_sidecar_paths()
            if os.path.lexists(database_path)
        ]
        for database_path in existing_database_files:
            if not stat.S_ISREG(database_path.lstat().st_mode):
                raise ConnectorSecurityError("unsafe_database_file")
        quarantine_suffix: str = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:8]}"
        quarantine_database_path: Path = self._db_path.with_name(
            f"{self._db_path.name}.corrupt-{quarantine_suffix}"
        )
        for database_path in existing_database_files:
            sidecar_suffix: str = database_path.name[len(self._db_path.name) :]
            quarantine_path: Path = self._db_path.with_name(
                f"{quarantine_database_path.name}{sidecar_suffix}"
            )
            try:
                os.link(database_path, quarantine_path, follow_symlinks=False)
                database_path.unlink()
            except OSError:
                if not quarantine_path.exists():
                    os.replace(database_path, quarantine_path)
        return quarantine_database_path

    def _database_sidecar_paths(self) -> tuple[Path, ...]:
        """Return the database and SQLite sidecars owned by this repository."""
        return (
            self._db_path,
            self._db_path.with_name(f"{self._db_path.name}-wal"),
            self._db_path.with_name(f"{self._db_path.name}-shm"),
        )

    @staticmethod
    def _is_corrupt_database_error(error: BaseException) -> bool:
        """Classify confirmed SQLite corruption but exclude lock and access failures."""
        if isinstance(error, _CorruptConnectorDatabaseError):
            return True
        if not isinstance(error, sqlite3.DatabaseError):
            return False
        error_code: Optional[int] = error.sqlite_errorcode
        if error_code is None:
            return False
        return error_code & 0xFF in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}

    def _open_readonly_database(self) -> sqlite3.Connection:
        """Open an existing database in read-only URI mode after regular-file checks."""
        database_path_state = self._db_path.lstat()
        if not stat.S_ISREG(database_path_state.st_mode):
            raise ConnectorSecurityError("unsafe_database_file")
        database_connection: sqlite3.Connection = sqlite3.connect(
            f"file:{quote(str(self._db_path), safe='/')}?mode=ro",
            uri=True,
            timeout=_BUSY_TIMEOUT_SECONDS,
            isolation_level=None,
        )
        try:
            self._ensure_supported_schema_version(connection=database_connection)
        except BaseException:
            database_connection.close()
            raise
        database_connection.row_factory = sqlite3.Row
        return database_connection

    def _read_active_snapshot_sync(self) -> ActiveConnectorSnapshotDAO:
        """Read active binding/connection pairs from one snapshot without credentials."""
        database_connection: sqlite3.Connection = self._open_readonly_database()
        try:
            database_connection.execute("BEGIN DEFERRED")
            binding_pairs: list[tuple[ConnectorBindingDAO, ProviderConnectionDAO]] = (
                self._select_binding_pairs_sync(
                    database_connection=database_connection,
                    query=BindingPairQueryDAO(require_connected=True, require_enabled=True),
                )
            )
            database_connection.commit()
            return ActiveConnectorSnapshotDAO(
                bindings=tuple(
                    ActiveBindingSnapshotDAO(binding=binding, connection=connection)
                    for binding, connection in binding_pairs
                )
            )
        except BaseException:
            database_connection.rollback()
            raise
        finally:
            database_connection.close()

    def _list_binding_inspections_sync(
        self, *, adapter_ref: Optional[str], connector_id: Optional[str]
    ) -> list[BindingInspectionDAO]:
        """Read every matching binding pair plus its credential emptiness from one read-only snapshot."""
        database_connection: sqlite3.Connection = self._open_readonly_database()
        try:
            database_connection.execute("BEGIN DEFERRED")
            binding_pairs: list[tuple[ConnectorBindingDAO, ProviderConnectionDAO]] = (
                self._select_binding_pairs_sync(
                    database_connection=database_connection,
                    query=BindingPairQueryDAO(
                        require_connected=False,
                        require_enabled=False,
                        adapter_ref=adapter_ref,
                        connector_id=connector_id,
                    ),
                )
            )
            inspections: list[BindingInspectionDAO] = [
                BindingInspectionDAO(
                    binding=binding,
                    connection=connection,
                    credential_empty=self._is_credential_row_empty_sync(
                        database_connection=database_connection, connection_id=connection.connection_id
                    ),
                )
                for binding, connection in binding_pairs
            ]
            database_connection.commit()
            return inspections
        except BaseException:
            database_connection.rollback()
            raise
        finally:
            database_connection.close()

    def _select_binding_pairs_sync(
        self, *, database_connection: sqlite3.Connection, query: BindingPairQueryDAO
    ) -> list[tuple[ConnectorBindingDAO, ProviderConnectionDAO]]:
        """Run the one binding/connection join, sorted by connector id, and map both rows to DAOs.

        Args:
            database_connection (sqlite3.Connection): Read connection with ``sqlite3.Row`` rows.
            query (BindingPairQueryDAO): Status, enabled, adapter and connector filters.

        Returns:
            list[tuple[ConnectorBindingDAO, ProviderConnectionDAO]]: Binding with its connection.
        """
        conditions: list[str] = []
        parameters: list[object] = []
        if query.require_connected:
            conditions.append("c.status = 'connected'")
        if query.require_enabled:
            conditions.append("b.enabled = 1")
        if query.adapter_ref is not None:
            conditions.append("b.adapter_ref = ?")
            parameters.append(query.adapter_ref)
        if query.connector_id is not None:
            conditions.append("b.connector_id = ?")
            parameters.append(query.connector_id)
        where_clause: str = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        binding_rows: list[sqlite3.Row] = database_connection.execute(
            "SELECT b.* FROM connector_bindings AS b "
            "JOIN provider_connections AS c ON c.connection_id = b.connection_id"
            f"{where_clause} ORDER BY b.connector_id",
            tuple(parameters),
        ).fetchall()
        binding_pairs: list[tuple[ConnectorBindingDAO, ProviderConnectionDAO]] = []
        for binding_row in binding_rows:
            connection_row: Optional[sqlite3.Row] = database_connection.execute(
                "SELECT * FROM provider_connections WHERE connection_id = ?",
                (binding_row["connection_id"],),
            ).fetchone()
            if connection_row is None:
                continue
            binding_pairs.append(
                (
                    self._build_binding_dao(binding_row=binding_row),
                    self._build_connection_dao(connection_row=connection_row),
                )
            )
        return binding_pairs

    def _is_credential_row_empty_sync(
        self, *, database_connection: sqlite3.Connection, connection_id: str
    ) -> bool:
        """Report whether a connection's credential row holds no secret; a missing row holds none either.

        The row is read on its own (no join), so a binding is never dropped for lack of a credential, and
        the credential is discarded here so no caller can see a secret value.
        """
        credential_row: Optional[sqlite3.Row] = database_connection.execute(
            "SELECT * FROM provider_credentials WHERE connection_id = ?", (connection_id,)
        ).fetchone()
        return credential_row is None or self._build_credential_dao(credential_row=credential_row).is_empty

    def _find_by_provider_with_bindings_sync(
        self, *, connection: sqlite3.Connection, provider_key: str
    ) -> tuple[Optional[ProviderConnectionDAO], tuple[ConnectorBindingDAO, ...]]:
        """Read provider connection and bindings from one consistent SQLite snapshot."""
        connection.execute("BEGIN DEFERRED")
        try:
            connection_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM provider_connections WHERE provider_key = ?", (provider_key,)
            ).fetchone()
            if connection_row is None:
                connection.commit()
                return None, ()
            binding_rows: list[sqlite3.Row] = connection.execute(
                "SELECT * FROM connector_bindings WHERE connection_id = ? ORDER BY connector_id",
                (connection_row["connection_id"],),
            ).fetchall()
            provider_connection: ProviderConnectionDAO = self._build_connection_dao(
                connection_row=connection_row
            )
            connector_bindings: tuple[ConnectorBindingDAO, ...] = tuple(
                self._build_binding_dao(binding_row=binding_row) for binding_row in binding_rows
            )
            connection.commit()
            return provider_connection, connector_bindings
        except BaseException:
            connection.rollback()
            raise

    def _find_by_provider_full_sync(
        self, *, connection: sqlite3.Connection, provider_key: str
    ) -> tuple[
        Optional[ProviderConnectionDAO], Optional[ProviderCredentialDAO], tuple[ConnectorBindingDAO, ...]
    ]:
        """Read provider connection, credential and bindings from one consistent snapshot."""
        connection.execute("BEGIN DEFERRED")
        try:
            connection_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM provider_connections WHERE provider_key = ?", (provider_key,)
            ).fetchone()
            if connection_row is None:
                connection.commit()
                return None, None, ()
            connection_id: str = str(connection_row["connection_id"])
            credential_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM provider_credentials WHERE connection_id = ?", (connection_id,)
            ).fetchone()
            binding_rows: list[sqlite3.Row] = connection.execute(
                "SELECT * FROM connector_bindings WHERE connection_id = ? ORDER BY connector_id",
                (connection_id,),
            ).fetchall()
            provider_connection: ProviderConnectionDAO = self._build_connection_dao(
                connection_row=connection_row
            )
            provider_credential: Optional[ProviderCredentialDAO] = (
                self._build_credential_dao(credential_row=credential_row)
                if credential_row is not None
                else None
            )
            connector_bindings: tuple[ConnectorBindingDAO, ...] = tuple(
                self._build_binding_dao(binding_row=binding_row) for binding_row in binding_rows
            )
            connection.commit()
            return provider_connection, provider_credential, connector_bindings
        except BaseException:
            connection.rollback()
            raise

    def _find_connection_and_credential_sync(
        self, *, connection: sqlite3.Connection, connection_id: str
    ) -> tuple[Optional[ProviderConnectionDAO], Optional[ProviderCredentialDAO]]:
        """Read one provider connection and its credential from one consistent snapshot."""
        connection.execute("BEGIN DEFERRED")
        try:
            connection_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM provider_connections WHERE connection_id = ?", (connection_id,)
            ).fetchone()
            credential_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM provider_credentials WHERE connection_id = ?", (connection_id,)
            ).fetchone()
            provider_connection: Optional[ProviderConnectionDAO] = (
                self._build_connection_dao(connection_row=connection_row)
                if connection_row is not None
                else None
            )
            provider_credential: Optional[ProviderCredentialDAO] = (
                self._build_credential_dao(credential_row=credential_row)
                if credential_row is not None
                else None
            )
            connection.commit()
            return provider_connection, provider_credential
        except BaseException:
            connection.rollback()
            raise

    def _find_binding_sync(
        self, *, connection: sqlite3.Connection, connector_id: str
    ) -> Optional[ConnectorBindingDAO]:
        """Find and map one connector binding from the worker-owned database."""
        binding_row: Optional[sqlite3.Row] = connection.execute(
            "SELECT * FROM connector_bindings WHERE connector_id = ?", (connector_id,)
        ).fetchone()
        return self._build_binding_dao(binding_row=binding_row) if binding_row is not None else None

    def _find_credential_sync(
        self, *, connection: sqlite3.Connection, connection_id: str
    ) -> Optional[ProviderCredentialDAO]:
        """Find and map one credential row from the worker-owned database."""
        credential_row: Optional[sqlite3.Row] = connection.execute(
            "SELECT * FROM provider_credentials WHERE connection_id = ?", (connection_id,)
        ).fetchone()
        return (
            self._build_credential_dao(credential_row=credential_row) if credential_row is not None else None
        )

    def _commit_connection_atomic_sync(
        self,
        *,
        connection: sqlite3.Connection,
        connection_dao: ProviderConnectionDAO,
        credential_dao: ProviderCredentialDAO,
        binding_dao: ConnectorBindingDAO,
        expected_connection_id: Optional[str],
        expected_security_version: Optional[int],
        expected_credential_version: Optional[int],
    ) -> ConnectionStatusDAO:
        """Commit all three rows or roll back after a failed generation compare."""
        connection.execute("BEGIN IMMEDIATE")
        try:
            current_connection_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM provider_connections WHERE provider_key = ?",
                (connection_dao.provider_key,),
            ).fetchone()
            self._ensure_expected_connection(
                current_connection_row=current_connection_row,
                expected_connection_id=expected_connection_id,
                expected_security_version=expected_security_version,
                expected_credential_version=expected_credential_version,
            )
            self._write_connection(connection=connection, connection_dao=connection_dao)
            self._write_credential(
                connection=connection, connection_dao=connection_dao, credential_dao=credential_dao
            )
            self._write_binding(connection=connection, binding_dao=binding_dao)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        return ConnectionStatusDAO(
            connector_id=binding_dao.connector_id,
            connection_id=connection_dao.connection_id,
            provider_key=connection_dao.provider_key,
            account_label=connection_dao.account_label,
            status=connection_dao.status.value,
            auth_method=connection_dao.auth_method,
            granted_scopes=connection_dao.granted_scopes,
            transport_mode=binding_dao.transport_mode,
        )

    def _ensure_expected_connection(
        self,
        *,
        current_connection_row: Optional[sqlite3.Row],
        expected_connection_id: Optional[str],
        expected_security_version: Optional[int],
        expected_credential_version: Optional[int],
    ) -> None:
        """Reject stale connection identity or version before any transaction write."""
        if expected_connection_id is None:
            if current_connection_row is not None:
                raise ConnectorStaleAuthorizationError("concurrent_first_connect_superseded")
            return
        if current_connection_row is None:
            raise ConnectorStaleAuthorizationError("connection_deleted_during_auth")
        if (
            current_connection_row["connection_id"] != expected_connection_id
            or current_connection_row["security_version"] != expected_security_version
            or current_connection_row["credential_version"] != expected_credential_version
        ):
            raise ConnectorStaleAuthorizationError("connection_changed_during_auth")

    @staticmethod
    def _write_connection(*, connection: sqlite3.Connection, connection_dao: ProviderConnectionDAO) -> None:
        """Insert or replace one provider connection inside the caller-owned transaction."""
        connection.execute(
            """INSERT INTO provider_connections (
                connection_id, provider_key, account_label, account_subject, auth_method, status,
                granted_scopes_json, expires_at, last_error_code, security_version, credential_version,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(connection_id) DO UPDATE SET
                provider_key=excluded.provider_key, account_label=excluded.account_label,
                account_subject=excluded.account_subject, auth_method=excluded.auth_method,
                status=excluded.status, granted_scopes_json=excluded.granted_scopes_json,
                expires_at=excluded.expires_at, last_error_code=excluded.last_error_code,
                security_version=excluded.security_version, credential_version=excluded.credential_version,
                updated_at=excluded.updated_at""",
            (
                connection_dao.connection_id,
                connection_dao.provider_key,
                connection_dao.account_label,
                connection_dao.account_subject,
                connection_dao.auth_method.value,
                connection_dao.status.value,
                json.dumps(connection_dao.granted_scopes, separators=(",", ":")),
                _format_utc_timestamp(value=connection_dao.expires_at) if connection_dao.expires_at else None,
                connection_dao.last_error_code,
                connection_dao.security_version,
                connection_dao.credential_version,
                _format_utc_timestamp(value=connection_dao.created_at),
                _format_utc_timestamp(value=connection_dao.updated_at),
            ),
        )

    @staticmethod
    def _write_credential(
        *,
        connection: sqlite3.Connection,
        connection_dao: ProviderConnectionDAO,
        credential_dao: ProviderCredentialDAO,
    ) -> None:
        """Insert or replace the matching plaintext credential row inside the transaction."""
        connection.execute(
            """INSERT INTO provider_credentials (
                connection_id, credential_version, access_token, refresh_token, token_type, session_key,
                extra_secrets_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(connection_id) DO UPDATE SET
                credential_version=excluded.credential_version, access_token=excluded.access_token,
                refresh_token=excluded.refresh_token, token_type=excluded.token_type,
                session_key=excluded.session_key, extra_secrets_json=excluded.extra_secrets_json,
                updated_at=excluded.updated_at""",
            (
                connection_dao.connection_id,
                credential_dao.credential_version,
                credential_dao.access_token,
                credential_dao.refresh_token,
                credential_dao.token_type,
                credential_dao.session_key,
                json.dumps(dict(credential_dao.extra_secrets), sort_keys=True, separators=(",", ":")),
                _format_utc_timestamp(value=connection_dao.updated_at),
            ),
        )

    @staticmethod
    def _write_binding(*, connection: sqlite3.Connection, binding_dao: ConnectorBindingDAO) -> None:
        """Insert or replace one connector binding with detached secret-free JSON values."""
        connection.execute(
            """INSERT INTO connector_bindings (
                connector_id, connection_id, transport_mode, adapter_ref, enabled, config_json,
                cached_actions_json, security_version, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(connector_id) DO UPDATE SET
                connection_id=excluded.connection_id, transport_mode=excluded.transport_mode,
                adapter_ref=excluded.adapter_ref, enabled=excluded.enabled, config_json=excluded.config_json,
                cached_actions_json=excluded.cached_actions_json, security_version=excluded.security_version,
                updated_at=excluded.updated_at""",
            (
                binding_dao.connector_id,
                binding_dao.connection_id,
                binding_dao.transport_mode.value,
                binding_dao.adapter_ref,
                int(binding_dao.enabled),
                json.dumps(dict(binding_dao.config), sort_keys=True, separators=(",", ":")),
                json.dumps(
                    [action.model_dump(mode="json") for action in binding_dao.cached_actions],
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                binding_dao.security_version,
                _format_utc_timestamp(value=binding_dao.created_at),
                _format_utc_timestamp(value=binding_dao.updated_at),
            ),
        )

    def _upsert_binding_only_sync(
        self,
        *,
        connection: sqlite3.Connection,
        binding_dao: ConnectorBindingDAO,
        expected_connection_security_version: int,
    ) -> ConnectionStatusDAO:
        """Upsert binding and increment its binding generation after a connection CAS."""
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM provider_connections WHERE connection_id = ?", (binding_dao.connection_id,)
            ).fetchone()
            if (
                connection_row is None
                or connection_row["security_version"] != expected_connection_security_version
            ):
                raise ConnectorStaleAuthorizationError("connection_changed_before_binding_update")
            self._write_binding(connection=connection, binding_dao=binding_dao)
            connection.commit()
            return ConnectionStatusDAO(
                connector_id=binding_dao.connector_id,
                connection_id=binding_dao.connection_id,
                provider_key=str(connection_row["provider_key"]),
                account_label=str(connection_row["account_label"]),
                status=ConnectorStatus(str(connection_row["status"])).value,
                auth_method=ConnectorAuthMethod(str(connection_row["auth_method"])),
                granted_scopes=tuple(json.loads(connection_row["granted_scopes_json"])),
                transport_mode=binding_dao.transport_mode,
                expires_at=(
                    _parse_utc_timestamp(value=connection_row["expires_at"])
                    if connection_row["expires_at"]
                    else None
                ),
            )
        except BaseException:
            connection.rollback()
            raise

    def _delete_binding_only_sync(
        self, *, connection: sqlite3.Connection, connector_id: str, connection_id: str
    ) -> bool:
        """Delete a binding and invalidate connection security snapshots in one transaction."""
        connection.execute("BEGIN IMMEDIATE")
        try:
            delete_cursor: sqlite3.Cursor = connection.execute(
                "DELETE FROM connector_bindings WHERE connector_id = ? AND connection_id = ?",
                (connector_id, connection_id),
            )
            if delete_cursor.rowcount:
                connection.execute(
                    "UPDATE provider_connections SET security_version = security_version + 1, "
                    "updated_at = ? WHERE connection_id = ?",
                    (_format_utc_timestamp(value=datetime.now(timezone.utc)), connection_id),
                )
            connection.commit()
            return delete_cursor.rowcount > 0
        except BaseException:
            connection.rollback()
            raise

    def _mark_connection_non_admitting_sync(
        self, *, connection: sqlite3.Connection, connection_id: str, error_code: str
    ) -> bool:
        """Mark a connection reauth-required and increment its security generation."""
        cursor: sqlite3.Cursor = connection.execute(
            "UPDATE provider_connections SET status = 'reauth_required', last_error_code = ?, "
            "security_version = security_version + 1, updated_at = ? WHERE connection_id = ?",
            (error_code, _format_utc_timestamp(value=datetime.now(timezone.utc)), connection_id),
        )
        return cursor.rowcount > 0

    def _delete_connection_cascade_sync(self, *, connection: sqlite3.Connection, connection_id: str) -> bool:
        """Delete one connection row and cascade credentials, bindings and policies."""
        cursor: sqlite3.Cursor = connection.execute(
            "DELETE FROM provider_connections WHERE connection_id = ?", (connection_id,)
        )
        return cursor.rowcount > 0

    def _set_policy_atomic_sync(
        self,
        *,
        connection: sqlite3.Connection,
        connector_id: str,
        connection_id: str,
        action_id: str,
        mode: ActionPolicyMode,
    ) -> ActionPolicyDAO:
        """Upsert a policy and increment binding security version atomically."""
        connection.execute("BEGIN IMMEDIATE")
        try:
            binding_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT connection_id FROM connector_bindings WHERE connector_id = ?", (connector_id,)
            ).fetchone()
            if binding_row is None or binding_row["connection_id"] != connection_id:
                raise ConnectorNotConnectedError("binding_not_connected")
            updated_at: datetime = datetime.now(timezone.utc)
            connection.execute(
                "INSERT INTO action_policies (policy_id, connector_id, action_id, mode, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(connector_id, action_id) DO UPDATE SET "
                "mode=excluded.mode, updated_at=excluded.updated_at",
                (str(uuid4()), connector_id, action_id, mode.value, _format_utc_timestamp(value=updated_at)),
            )
            connection.execute(
                "UPDATE connector_bindings SET security_version = security_version + 1, updated_at = ? "
                "WHERE connector_id = ?",
                (_format_utc_timestamp(value=updated_at), connector_id),
            )
            policy_row: sqlite3.Row = connection.execute(
                "SELECT * FROM action_policies WHERE connector_id = ? AND action_id = ?",
                (connector_id, action_id),
            ).fetchone()
            connection.commit()
            return self._build_policy_dao(policy_row=policy_row)
        except BaseException:
            connection.rollback()
            raise

    def _list_policies_sync(
        self, *, connection: sqlite3.Connection, connector_id: Optional[str]
    ) -> list[ActionPolicyDAO]:
        """Return policies sorted by connector and action identifiers."""
        if connector_id is None:
            policy_rows: list[sqlite3.Row] = connection.execute(
                "SELECT * FROM action_policies ORDER BY connector_id, action_id"
            ).fetchall()
        else:
            policy_rows = connection.execute(
                "SELECT * FROM action_policies WHERE connector_id = ? ORDER BY connector_id, action_id",
                (connector_id,),
            ).fetchall()
        return [self._build_policy_dao(policy_row=policy_row) for policy_row in policy_rows]

    def _commit_refresh_cas_sync(
        self,
        *,
        connection: sqlite3.Connection,
        connection_id: str,
        expected_security_version: int,
        expected_credential_version: int,
        credential_dao: ProviderCredentialDAO,
        expires_at: Optional[datetime],
        granted_scopes: tuple[str, ...],
        account_subject: Optional[str],
        account_label: Optional[str],
        increment_security_version: bool,
    ) -> ProviderCredentialDAO:
        """Commit refreshed metadata and credentials under the observed connection generations."""
        next_credential_version: int = expected_credential_version + 1
        refreshed_credential: ProviderCredentialDAO = credential_dao.model_copy(
            update={"credential_version": next_credential_version}
        )
        connection.execute("BEGIN IMMEDIATE")
        try:
            update_cursor: sqlite3.Cursor = connection.execute(
                "UPDATE provider_connections SET credential_version = ?, expires_at = ?, granted_scopes_json = ?, "
                "account_subject = COALESCE(?, account_subject), account_label = COALESCE(?, account_label), "
                "last_error_code = NULL, security_version = security_version + ?, updated_at = ? "
                "WHERE connection_id = ? AND status = 'connected' AND security_version = ? AND credential_version = ?",
                (
                    next_credential_version,
                    _format_utc_timestamp(value=expires_at) if expires_at is not None else None,
                    json.dumps(granted_scopes, separators=(",", ":")),
                    account_subject,
                    account_label,
                    int(increment_security_version),
                    _format_utc_timestamp(value=datetime.now(timezone.utc)),
                    connection_id,
                    expected_security_version,
                    expected_credential_version,
                ),
            )
            if not update_cursor.rowcount:
                raise ConnectorStaleAuthorizationError("connection_changed_during_refresh")
            self._update_credential(
                connection=connection, connection_id=connection_id, credential=refreshed_credential
            )
            connection.commit()
            return refreshed_credential
        except BaseException:
            connection.rollback()
            raise

    def _transition_reauth_required_cas_sync(
        self,
        *,
        connection: sqlite3.Connection,
        connection_id: str,
        expected_security_version: int,
        expected_credential_version: int,
        error_code: str,
    ) -> bool:
        """Transition only the exact connected generation to reauth-required."""
        cursor: sqlite3.Cursor = connection.execute(
            "UPDATE provider_connections SET status = 'reauth_required', last_error_code = ?, "
            "security_version = security_version + 1, updated_at = ? "
            "WHERE connection_id = ? AND status = 'connected' AND security_version = ? AND credential_version = ?",
            (
                error_code,
                _format_utc_timestamp(value=datetime.now(timezone.utc)),
                connection_id,
                expected_security_version,
                expected_credential_version,
            ),
        )
        return cursor.rowcount > 0

    def _record_refresh_transport_error_cas_sync(
        self,
        *,
        connection: sqlite3.Connection,
        connection_id: str,
        expected_security_version: int,
        expected_credential_version: int,
        error_code: str,
    ) -> bool:
        """Record a transport error on the matching connected generation without version changes."""
        cursor: sqlite3.Cursor = connection.execute(
            "UPDATE provider_connections SET last_error_code = ?, updated_at = ? "
            "WHERE connection_id = ? AND status = 'connected' AND security_version = ? AND credential_version = ?",
            (
                error_code,
                _format_utc_timestamp(value=datetime.now(timezone.utc)),
                connection_id,
                expected_security_version,
                expected_credential_version,
            ),
        )
        return cursor.rowcount > 0

    def _find_authorization_snapshot_sync(
        self, *, connection: sqlite3.Connection, connector_id: str, action_id: str
    ) -> Optional[AuthorizationSnapshotFactsDAO]:
        """Read authorization facts atomically while excluding the credential table."""
        connection.execute("BEGIN DEFERRED")
        try:
            binding_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM connector_bindings WHERE connector_id = ?", (connector_id,)
            ).fetchone()
            if binding_row is None:
                connection.commit()
                return None
            connection_row: Optional[sqlite3.Row] = connection.execute(
                "SELECT * FROM provider_connections WHERE connection_id = ?",
                (binding_row["connection_id"],),
            ).fetchone()
            if connection_row is None:
                connection.commit()
                return None
            cached_actions: object = json.loads(str(binding_row["cached_actions_json"]))
            action_spec: Optional[ConnectorActionSpecDAO] = self._find_action_spec(
                cached_actions=cached_actions,
                action_id=action_id,
            )
            if action_spec is None:
                connection.commit()
                return None
            policy_rows: list[sqlite3.Row] = connection.execute(
                "SELECT * FROM action_policies WHERE connector_id = ? ORDER BY action_id", (connector_id,)
            ).fetchall()
            snapshot: AuthorizationSnapshotFactsDAO = AuthorizationSnapshotFactsDAO(
                connection=self._build_connection_dao(connection_row=connection_row),
                binding=self._build_binding_dao(binding_row=binding_row),
                action_spec=action_spec,
                policies=tuple(self._build_policy_dao(policy_row=policy_row) for policy_row in policy_rows),
            )
            connection.commit()
            return snapshot
        except ConnectorConfigError:
            connection.rollback()
            raise
        except (json.JSONDecodeError, TypeError, ValueError, KeyError) as error:
            connection.rollback()
            raise ConnectorConfigError("corrupt_cached_metadata") from error
        except BaseException:
            connection.rollback()
            raise

    def _record_audit_sync(self, *, connection: sqlite3.Connection, audit_entry: ActionAuditEntryDAO) -> None:
        """Insert one redacted audit row without a foreign key to connection state."""
        connection.execute(
            "INSERT INTO action_audit_log (audit_id, connector_id, connection_id, action_id, action_class, "
            "decision, outcome, summary_redacted, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                audit_entry.audit_id,
                audit_entry.connector_id,
                audit_entry.connection_id,
                audit_entry.action_id,
                audit_entry.action_class.value,
                audit_entry.decision,
                audit_entry.outcome.value,
                audit_entry.summary_redacted,
                _format_utc_timestamp(value=audit_entry.created_at),
            ),
        )

    @staticmethod
    def _find_action_spec(*, cached_actions: object, action_id: str) -> Optional[ConnectorActionSpecDAO]:
        """Validate cached action JSON and return the requested declaration if present."""
        if not isinstance(cached_actions, list):
            raise ConnectorConfigError("corrupt_cached_metadata")
        for cached_action in cached_actions:
            action_spec: ConnectorActionSpecDAO = ConnectorActionSpecDAO.model_validate(cached_action)
            if action_spec.action_id == action_id:
                return action_spec
        return None

    @staticmethod
    def _update_credential(
        *, connection: sqlite3.Connection, connection_id: str, credential: ProviderCredentialDAO
    ) -> None:
        """Update exactly one matching credential row inside its caller's transaction."""
        update_cursor: sqlite3.Cursor = connection.execute(
            "UPDATE provider_credentials SET credential_version = ?, access_token = ?, refresh_token = ?, "
            "token_type = ?, session_key = ?, extra_secrets_json = ?, updated_at = ? WHERE connection_id = ?",
            (
                credential.credential_version,
                credential.access_token,
                credential.refresh_token,
                credential.token_type,
                credential.session_key,
                json.dumps(dict(credential.extra_secrets), sort_keys=True, separators=(",", ":")),
                _format_utc_timestamp(value=datetime.now(timezone.utc)),
                connection_id,
            ),
        )
        if update_cursor.rowcount != 1:
            raise ConnectorStaleAuthorizationError("connection_credential_missing")

    @staticmethod
    def _ensure_credential_matches_connection(
        *, connection: ProviderConnectionDAO, credential: ProviderCredentialDAO
    ) -> None:
        """Require a credential row generation to match its provider connection."""
        if credential.credential_version != connection.credential_version:
            raise ConnectorConfigError("credential_version_mismatch")
        connection.ensure_credential_present_when_connected(credential=credential)

    @staticmethod
    def _build_connection_dao(*, connection_row: sqlite3.Row) -> ProviderConnectionDAO:
        """Map a named SQLite connection row into its validated domain DAO."""
        return ProviderConnectionDAO(
            connection_id=str(connection_row["connection_id"]),
            provider_key=str(connection_row["provider_key"]),
            account_label=str(connection_row["account_label"]),
            account_subject=connection_row["account_subject"],
            auth_method=ConnectorAuthMethod(str(connection_row["auth_method"])),
            status=ConnectorStatus(str(connection_row["status"])),
            granted_scopes=tuple(json.loads(str(connection_row["granted_scopes_json"]))),
            expires_at=(
                _parse_utc_timestamp(value=str(connection_row["expires_at"]))
                if connection_row["expires_at"]
                else None
            ),
            last_error_code=connection_row["last_error_code"],
            security_version=int(connection_row["security_version"]),
            credential_version=int(connection_row["credential_version"]),
            created_at=_parse_utc_timestamp(value=str(connection_row["created_at"])),
            updated_at=_parse_utc_timestamp(value=str(connection_row["updated_at"])),
        )

    @staticmethod
    def _build_binding_dao(*, binding_row: sqlite3.Row) -> ConnectorBindingDAO:
        """Map a named SQLite binding row and detached JSON columns into a DAO."""
        cached_actions_value: object = json.loads(str(binding_row["cached_actions_json"]))
        if not isinstance(cached_actions_value, list):
            raise ConnectorConfigError("corrupt_cached_metadata")
        return ConnectorBindingDAO(
            connector_id=str(binding_row["connector_id"]),
            connection_id=str(binding_row["connection_id"]),
            transport_mode=ConnectorTransportMode(str(binding_row["transport_mode"])),
            adapter_ref=binding_row["adapter_ref"],
            enabled=bool(binding_row["enabled"]),
            config=json.loads(str(binding_row["config_json"])),
            cached_actions=tuple(
                ConnectorActionSpecDAO.model_validate(action) for action in cached_actions_value
            ),
            security_version=int(binding_row["security_version"]),
            created_at=_parse_utc_timestamp(value=str(binding_row["created_at"])),
            updated_at=_parse_utc_timestamp(value=str(binding_row["updated_at"])),
        )

    @staticmethod
    def _build_credential_dao(*, credential_row: sqlite3.Row) -> ProviderCredentialDAO:
        """Map a named SQLite credential row without exposing secrets in repr."""
        return ProviderCredentialDAO(
            credential_version=int(credential_row["credential_version"]),
            access_token=credential_row["access_token"],
            refresh_token=credential_row["refresh_token"],
            token_type=credential_row["token_type"],
            session_key=credential_row["session_key"],
            extra_secrets=json.loads(str(credential_row["extra_secrets_json"])),
        )

    @staticmethod
    def _build_policy_dao(*, policy_row: sqlite3.Row) -> ActionPolicyDAO:
        """Map a named SQLite action policy row into its validated DAO."""
        return ActionPolicyDAO(
            policy_id=str(policy_row["policy_id"]),
            connector_id=str(policy_row["connector_id"]),
            action_id=str(policy_row["action_id"]),
            mode=ActionPolicyMode(str(policy_row["mode"])),
            updated_at=_parse_utc_timestamp(value=str(policy_row["updated_at"])),
        )

    @staticmethod
    def _checkpoint_wal_full_sync(*, connection: sqlite3.Connection) -> None:
        """Require a FULL checkpoint to finish without busy readers."""
        checkpoint_result: tuple[object, ...] = connection.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
        if checkpoint_result[0] != 0:
            raise sqlite3.OperationalError("WAL checkpoint remained busy")


def _format_utc_timestamp(*, value: datetime) -> str:
    """Format an aware datetime as ISO-8601 UTC text for SQLite."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Datetime must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def _parse_utc_timestamp(*, value: str) -> datetime:
    """Parse a stored ISO-8601 timestamp and normalize it to aware UTC."""
    parsed_datetime: datetime = datetime.fromisoformat(value)
    if parsed_datetime.tzinfo is None or parsed_datetime.utcoffset() is None:
        raise ConnectorConfigError("corrupt_timestamp")
    return parsed_datetime.astimezone(timezone.utc)
