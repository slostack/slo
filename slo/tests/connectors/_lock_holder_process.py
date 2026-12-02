"""Subprocess helper for connector lock and SQLite repository tests."""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path

from src.connectors.locks import CrossProcessFileLock
from src.connectors.repository import ConnectorMetadataRepository


def _arguments() -> argparse.Namespace:
    """Parse test-owned resource paths and helper mode."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser()
    parser.add_argument("--locks-dir", type=Path)
    parser.add_argument("--lock-name")
    parser.add_argument("--connectors-dir", type=Path)
    parser.add_argument("--mode", choices=("lock", "open", "hold-write", "snapshot-writer"), default="lock")
    parser.add_argument("--connection-id")
    return parser.parse_args()


async def _hold_lock(*, lock_path: Path) -> None:
    """Hold an exclusive real flock until the parent sends a release line."""
    lock: CrossProcessFileLock = CrossProcessFileLock(path=lock_path)
    await lock.acquire(exclusive=True)
    print("locked", flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    await lock.release()


def _hold_write_transaction(*, database_path: Path) -> None:
    """Hold an exclusive DELETE-journal transaction until the parent sends a release line."""
    database_connection: sqlite3.Connection = sqlite3.connect(database_path, timeout=5.0)
    database_connection.execute("BEGIN IMMEDIATE")
    print("locked", flush=True)
    sys.stdin.readline()
    database_connection.rollback()
    database_connection.close()


def _hold_snapshot_writer(*, database_path: Path, connection_id: str) -> None:
    """Hold matching connection/binding updates in one uncommitted writer transaction."""
    database_connection: sqlite3.Connection = sqlite3.connect(database_path, timeout=5.0)
    database_connection.execute("BEGIN IMMEDIATE")
    database_connection.execute(
        "UPDATE provider_connections SET account_label = 'New label' WHERE connection_id = ?",
        (connection_id,),
    )
    database_connection.execute(
        'UPDATE connector_bindings SET config_json = \'{"generation":"new"}\' ' "WHERE connection_id = ?",
        (connection_id,),
    )
    print("ready", flush=True)
    sys.stdin.readline()
    database_connection.commit()
    database_connection.close()


async def _open_repository(*, connectors_dir: Path) -> None:
    """Open and close one repository against the supplied connectors directory."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    await repository.open()
    await repository.close()
    print("opened", flush=True)


async def main() -> None:
    """Dispatch one helper mode and propagate its outcome to the parent."""
    arguments: argparse.Namespace = _arguments()
    if arguments.mode == "lock":
        if arguments.locks_dir is None or arguments.lock_name is None:
            raise ValueError("lock mode needs --locks-dir and --lock-name")
        await _hold_lock(lock_path=arguments.locks_dir / arguments.lock_name)
        return
    if arguments.connectors_dir is None:
        raise ValueError("repository mode needs --connectors-dir")
    if arguments.mode == "hold-write":
        _hold_write_transaction(database_path=arguments.connectors_dir / "connectors.db")
        return
    if arguments.mode == "snapshot-writer":
        if arguments.connection_id is None:
            raise ValueError("snapshot-writer mode needs --connection-id")
        _hold_snapshot_writer(
            database_path=arguments.connectors_dir / "connectors.db",
            connection_id=arguments.connection_id,
        )
        return
    await _open_repository(connectors_dir=arguments.connectors_dir)


if __name__ == "__main__":
    asyncio.run(main())
