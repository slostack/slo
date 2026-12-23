"""Pre-migration backup of ``connectors.db`` (spec 121 section 8.7.7)."""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.connectors.errors import ConnectorConfigError

_LOGGER: logging.Logger = logging.getLogger(__name__)
_DATABASE_FILE_NAME: str = "connectors.db"
_BACKUP_NAME_PREFIX: str = f"{_DATABASE_FILE_NAME}.pre-v2-"


class ConnectorDatabaseBackup:
    """Owns the one pre-migration copy of connectors.db.

    The copy is a complete schema-v1 database. It holds plaintext secrets like the database itself,
    so it is created private (mode 0600) and is never overwritten or deleted by Slo.
    """

    @classmethod
    def create_before_v2_migration(
        cls, *, connection: sqlite3.Connection, connectors_dir: Path, now: Optional[datetime] = None
    ) -> Path:
        """Copy the open v1 database to ``<connectors_dir>/connectors.db.pre-v2-<UTC timestamp>``.

        Order: best-effort ``PRAGMA wal_checkpoint(PASSIVE)`` (never waits for readers); create the
        file with ``O_CREAT | O_EXCL`` and mode 0600; ``sqlite3.Connection.backup()`` into it. A file
        this call created is deleted on failure; a pre-existing file is never touched.

        Args:
            connection (sqlite3.Connection): Open connection to the v1 database.
            connectors_dir (Path): Private connectors directory that receives the backup.
            now (Optional[datetime]): Timestamp for the name; defaults to the current UTC time.

        Returns:
            Path: The backup file.

        Raises:
            ConnectorConfigError: ``schema_backup_failed``; the database is not touched.
        """
        timestamp: datetime = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        backup_path: Path = connectors_dir / f"{_BACKUP_NAME_PREFIX}{timestamp:%Y%m%dT%H%M%S%fZ}"
        cls._checkpoint_best_effort(connection=connection)
        created_by_this_call: bool = False
        try:
            file_descriptor: int = os.open(
                path=str(backup_path),
                flags=os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                mode=0o600,
            )
            created_by_this_call = True
            os.close(file_descriptor)
            cls._copy_into(connection=connection, backup_path=backup_path)
        except (OSError, sqlite3.Error) as error:
            _LOGGER.warning("connectors.db backup failed: %s", error)
            if created_by_this_call:
                backup_path.unlink(missing_ok=True)
            raise ConnectorConfigError("schema_backup_failed") from None
        return backup_path

    @staticmethod
    def _checkpoint_best_effort(*, connection: sqlite3.Connection) -> None:
        """Keep the copy compact; PASSIVE never calls the busy handler and its result is ignored."""
        try:
            connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        except sqlite3.Error:
            return

    @staticmethod
    def _copy_into(*, connection: sqlite3.Connection, backup_path: Path) -> None:
        """Copy a consistent snapshot into the freshly created file as one self-contained database."""
        target: sqlite3.Connection = sqlite3.connect(str(backup_path))
        try:
            connection.backup(target)
            target.execute("PRAGMA journal_mode=DELETE").fetchall()
        finally:
            target.close()
