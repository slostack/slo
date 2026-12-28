"""Real SQLite startup contention through schedule creation, without database doubles."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.schedules.dao import IntervalTriggerDAO, NewScheduleDAO, ScheduleDAO
from src.schedules.database import ScheduleDatabase
from src.schedules.invocation_repository import ScheduleInvocationRepository
from src.schedules.repository import ScheduleRepository
from src.schedules.service import ScheduleService

_LOCK_HOLDER: str = """
import sqlite3, sys
connection = sqlite3.connect(database=sys.argv[1], isolation_level=None)
try:
    connection.execute('BEGIN IMMEDIATE')
    print('locked', flush=True)
    sys.stdin.readline()
    connection.rollback()
finally:
    connection.close()
"""


@asynccontextmanager
async def _reserved_writer(*, db_path: Path) -> AsyncIterator[None]:
    """Hold a real rollback-journal writer in a child until the test releases stdin.

    Args:
        db_path (Path): Database inside the test's resolved temporary directory.

    Yields:
        None: Only after the child confirms its SQLite write reservation.
    """
    child: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _LOCK_HOLDER,
        str(db_path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert child.stdout is not None
    try:
        assert await asyncio.wait_for(child.stdout.readline(), timeout=10) == b"locked\n"
        yield
    finally:
        _, stderr = await asyncio.wait_for(child.communicate(input=b"release\n"), timeout=10)
        assert child.returncode == 0, stderr.decode()


def _service(*, database: ScheduleDatabase) -> ScheduleService:
    """Bind the real schedule repositories to the caller-owned disposable database."""
    return ScheduleService(
        database=database,
        schedules=ScheduleRepository(),
        invocations=ScheduleInvocationRepository(),
        session_history=None,
    )


async def _create(*, service: ScheduleService, name: str) -> ScheduleDAO:
    """Create one schedule through the same domain entry point used by the CLI."""
    return await service.create(
        new_schedule=NewScheduleDAO(name=name, prompt="P", trigger=IntervalTriggerDAO(every_seconds=3600)),
        now=datetime.now(tz=timezone.utc),
    )


async def test_create_waits_for_wal_conversion_without_blocking_another_home(tmp_path: Path) -> None:
    """A reserved writer must not make WAL conversion fail before the busy budget expires."""
    db_path: Path = (tmp_path / "schedules.db").resolve()
    other_path: Path = (tmp_path / "other-home.db").resolve()
    assert db_path.is_relative_to(tmp_path.resolve()) and other_path.is_relative_to(tmp_path.resolve())
    database: ScheduleDatabase = ScheduleDatabase(db_path=db_path)
    service: ScheduleService = _service(database=database)
    other_service: ScheduleService = _service(database=ScheduleDatabase(db_path=other_path))
    creator: asyncio.Task[ScheduleDAO] | None = None
    try:
        async with _reserved_writer(db_path=db_path):
            creator = asyncio.create_task(_create(service=service, name="Contended"))
            # The writer is held until this returns, so finishing at all proves independence. The
            # limit only has to stay below the five-second busy budget of the waiting creator.
            other: ScheduleDAO = await asyncio.wait_for(
                _create(service=other_service, name="Independent"), timeout=4.5
            )
            assert other.name == "Independent"
            # This is a bounded negative assertion while the child holds the
            # lock, not a sleep/retry to make concurrent creation succeed.
            finished, _ = await asyncio.wait({creator}, timeout=0.2)
            if finished:
                await creator  # Preserve the actual SQLite error on regression.
                pytest.fail("Schedule creation completed while another process held its write lock")
        created: ScheduleDAO = await asyncio.wait_for(creator, timeout=10)
        async with database.transaction() as transaction:
            schedules: list[sqlite3.Row] = await transaction.fetch_all(sql="SELECT id, name FROM schedules")
            assert [tuple(schedule) for schedule in schedules] == [(str(created.id), "Contended")]
            for pragma, expected in (("journal_mode", "wal"), ("busy_timeout", 5000), ("foreign_keys", 1)):
                setting: sqlite3.Row | None = await transaction.fetch_one(sql=f"PRAGMA {pragma}")
                assert setting is not None and setting[0] == expected
    finally:
        if creator is not None:
            await asyncio.gather(creator, return_exceptions=True)
        await service.close()
        await other_service.close()


async def test_persistent_wal_contention_expires_and_same_database_can_reopen(tmp_path: Path) -> None:
    """Permanent contention remains an error; a failed open does not poison the next create."""
    db_path: Path = (tmp_path / "schedules.db").resolve()
    assert db_path.is_relative_to(tmp_path.resolve())
    database: ScheduleDatabase = ScheduleDatabase(db_path=db_path)
    service: ScheduleService = _service(database=database)
    try:
        async with _reserved_writer(db_path=db_path):
            started: float = time.monotonic()
            with pytest.raises(sqlite3.OperationalError) as rejected:
                await asyncio.wait_for(_create(service=service, name="Blocked"), timeout=8)
            elapsed: float = time.monotonic() - started
            assert rejected.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert 4.5 <= elapsed < 8, f"WAL contention ignored the five-second busy budget: {elapsed}"
        created: ScheduleDAO = await _create(service=service, name="Recovered")
        async with database.transaction() as transaction:
            schedules: list[sqlite3.Row] = await transaction.fetch_all(sql="SELECT id, name FROM schedules")
            assert [tuple(schedule) for schedule in schedules] == [(str(created.id), "Recovered")]
    finally:
        await service.close()


async def test_cancelled_wal_wait_rolls_back_before_next_create(tmp_path: Path) -> None:
    """Cancelling startup never inserts the cancelled schedule or strands an open transaction."""
    db_path: Path = (tmp_path / "schedules.db").resolve()
    assert db_path.is_relative_to(tmp_path.resolve())
    database: ScheduleDatabase = ScheduleDatabase(db_path=db_path)
    service: ScheduleService = _service(database=database)
    creator: asyncio.Task[ScheduleDAO] | None = None
    try:
        async with _reserved_writer(db_path=db_path):
            creator = asyncio.create_task(_create(service=service, name="Cancelled"))
            finished, _ = await asyncio.wait({creator}, timeout=0.2)
            assert not finished, "Startup must wait for the held writer"
            creator.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(creator, timeout=10)
        created: ScheduleDAO = await _create(service=service, name="After cancellation")
        async with database.transaction() as transaction:
            schedules: list[sqlite3.Row] = await transaction.fetch_all(sql="SELECT id, name FROM schedules")
            assert [tuple(schedule) for schedule in schedules] == [(str(created.id), "After cancellation")]
    finally:
        if creator is not None:
            await asyncio.gather(creator, return_exceptions=True)
        await service.close()


async def test_non_busy_startup_error_is_not_retried_or_replaced(tmp_path: Path) -> None:
    """A malformed database fails promptly and remains byte-for-byte unchanged."""
    db_path: Path = (tmp_path / "schedules.db").resolve()
    assert db_path.is_relative_to(tmp_path.resolve())
    malformed: bytes = b"not a SQLite database" * 100
    db_path.write_bytes(malformed)
    service: ScheduleService = _service(database=ScheduleDatabase(db_path=db_path))
    try:
        with pytest.raises(sqlite3.DatabaseError) as rejected:
            await asyncio.wait_for(_create(service=service, name="Rejected"), timeout=2)
        assert rejected.value.sqlite_errorcode == sqlite3.SQLITE_NOTADB
        assert db_path.read_bytes() == malformed
    finally:
        await service.close()
