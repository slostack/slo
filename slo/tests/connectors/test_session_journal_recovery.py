"""Journaled native-session promotion and recovery against real disk and SQLite."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.dao import ConnectRequestDAO, SessionPromotionJournalDAO
from src.connectors.errors import ConnectorBusyError, ConnectorSecurityError
from src.connectors.service import ConnectorService

_REPO_ROOT: Path = Path(__file__).resolve().parents[2]
_LOCK_HOLDER: Path = Path(__file__).with_name("_lock_holder_process.py")
_ADAPTER_REFERENCE: str = "tests.connectors._fakes:FakeSessionConnector"


class FakeSessionCallbacks:
    """Return a test phone number for the real FakeSessionConnector journey."""

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Reject OAuth presentation for a native-session adapter."""
        raise AssertionError("Native session authentication must not present OAuth authorization.")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Reject secret prompts that the native-session fake does not use."""
        raise AssertionError("Native session authentication must not request a secret.")

    def __init__(self, *, phone_number: str = "5551234567") -> None:
        """Store the test number that determines both the local marker and SQLite session key."""
        self._phone_number: str = phone_number

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: str | None = None) -> str:
        """Return a deterministic phone number without introducing an external account."""
        return self._phone_number

    async def wait_for_manual_response(self) -> str:
        """Reject OAuth redirect waits for a native-session adapter."""
        raise AssertionError("Native session authentication must not wait for OAuth redirect input.")


async def test_fresh_session_promotion_commits_matching_key_and_live_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Promote the authenticated staging directory alongside its atomic SQLite credential."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    connection_status = await service.connect(
        request=ConnectRequestDAO(
            connector_id="fake_session",
            adapter_reference="tests.connectors._fakes:FakeSessionConnector",
        ),
        callbacks=FakeSessionCallbacks(),
    )

    assert connection_status.connection_id is not None
    live_session_dir: Path = connectors_dir / "sessions" / "fake_session" / connection_status.connection_id
    session_marker: str = (live_session_dir / "session.marker").read_text(encoding="utf-8")
    database_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    stored_session_key: str = database_connection.execute(
        "SELECT session_key FROM provider_credentials WHERE connection_id = ?",
        (connection_status.connection_id,),
    ).fetchone()[0]
    database_connection.close()
    assert session_marker == f"session:{stored_session_key.removeprefix('fake-session-')}"
    assert not tuple((connectors_dir / "sessions" / "fake_session").glob("*.journal.json"))
    await service.close()


async def test_native_session_commit_failures_restore_fresh_and_reconnect_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Roll back fresh and reconnect session files when the real SQLite commit aborts."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    fresh_failure_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    fresh_failure_connection.executescript(
        "CREATE TRIGGER fail_session_insert BEFORE INSERT ON provider_connections "
        "BEGIN SELECT RAISE(ABORT, 'commit rejected'); END;"
    )
    fresh_failure_connection.close()
    with pytest.raises(sqlite3.IntegrityError):
        await service.connect(
            request=ConnectRequestDAO(connector_id="fake_session", adapter_reference=_ADAPTER_REFERENCE),
            callbacks=FakeSessionCallbacks(),
        )
    sessions_root: Path = connectors_dir / "sessions" / "fake_session"
    assert not tuple(sessions_root.glob(".staging-*"))
    assert not tuple(sessions_root.glob("*.journal.json"))
    failure_database: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    assert failure_database.execute("SELECT COUNT(*) FROM provider_connections").fetchone() == (0,)
    failure_database.close()
    await service.close()

    reconnect_dir: Path = tmp_path / "reconnect"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(reconnect_dir))
    reconnect_service: ConnectorService = ConnectorService.build(connectors_dir=reconnect_dir)
    original_status = await reconnect_service.connect(
        request=ConnectRequestDAO(connector_id="fake_session", adapter_reference=_ADAPTER_REFERENCE),
        callbacks=FakeSessionCallbacks(phone_number="5551112222"),
    )
    assert original_status.connection_id is not None
    original_live_dir: Path = reconnect_dir / "sessions" / "fake_session" / original_status.connection_id
    original_marker: bytes = (original_live_dir / "session.marker").read_bytes()
    reconnect_database: sqlite3.Connection = sqlite3.connect(reconnect_dir / "connectors.db")
    original_session_key: str = reconnect_database.execute(
        "SELECT session_key FROM provider_credentials WHERE connection_id = ?",
        (original_status.connection_id,),
    ).fetchone()[0]
    reconnect_database.execute(
        "CREATE TRIGGER fail_session_update BEFORE UPDATE ON provider_connections "
        "BEGIN SELECT RAISE(ABORT, 'commit rejected'); END;"
    )
    reconnect_database.close()
    with pytest.raises(sqlite3.IntegrityError):
        await reconnect_service.connect(
            request=ConnectRequestDAO(
                connector_id="fake_session",
                adapter_reference=_ADAPTER_REFERENCE,
                force_reauth=True,
            ),
            callbacks=FakeSessionCallbacks(phone_number="5559998888"),
        )
    assert (original_live_dir / "session.marker").read_bytes() == original_marker
    reconnect_database = sqlite3.connect(reconnect_dir / "connectors.db")
    assert (
        reconnect_database.execute(
            "SELECT session_key FROM provider_credentials WHERE connection_id = ?",
            (original_status.connection_id,),
        ).fetchone()[0]
        == original_session_key
    )
    reconnect_database.close()
    assert not tuple((reconnect_dir / "sessions" / "fake_session").glob("*.journal.json"))
    assert not tuple((reconnect_dir / "sessions" / "fake_session").glob(".rollback-*"))
    await reconnect_service.close()


@pytest.mark.parametrize("commit_failure", [False, True])
async def test_cancelled_session_commit_settles_before_forward_or_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit_failure: bool
) -> None:
    """Settle a cancelled native-session commit before choosing forward or rollback recovery."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    if commit_failure:
        database_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
        database_connection.executescript(
            "CREATE TRIGGER fail_cancelled_session_insert BEFORE INSERT ON provider_connections "
            "BEGIN SELECT RAISE(ABORT, 'commit rejected'); END;"
        )
        database_connection.close()
    lock_holder: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(_LOCK_HOLDER),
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
    connect_task: asyncio.Task[object] | None = None
    try:
        assert lock_holder.stdout is not None
        assert await asyncio.wait_for(lock_holder.stdout.readline(), timeout=10.0) == b"locked\n"
        connect_task = asyncio.create_task(
            service.connect(
                request=ConnectRequestDAO(connector_id="fake_session", adapter_reference=_ADAPTER_REFERENCE),
                callbacks=FakeSessionCallbacks(),
            )
        )
        sessions_root: Path = connectors_dir / "sessions" / "fake_session"
        is_session_commit_running: bool = False
        async with asyncio.timeout(10.0):
            while not tuple(sessions_root.glob("*.journal.json")):
                await asyncio.sleep(0.01)
            session_journal_path: Path = next(sessions_root.glob("*.journal.json"))
            promoted_session_dir: Path = sessions_root / session_journal_path.name.removesuffix(
                ".journal.json"
            )
            while not promoted_session_dir.is_dir():
                await asyncio.sleep(0.01)
            is_session_commit_running = True
        if is_session_commit_running:
            assert not connect_task.done()
        connect_task.cancel()
        assert lock_holder.stdin is not None
        lock_holder.stdin.write(b"release\n")
        await lock_holder.stdin.drain()
        with pytest.raises(asyncio.CancelledError):
            await connect_task
        assert await asyncio.wait_for(lock_holder.wait(), timeout=10.0) == 0
    finally:
        if lock_holder.returncode is None:
            if lock_holder.stdin is not None:
                lock_holder.stdin.write(b"release\n")
                await lock_holder.stdin.drain()
            await asyncio.wait_for(lock_holder.wait(), timeout=10.0)
        if connect_task is not None and not connect_task.done():
            connect_task.cancel()
            await asyncio.gather(connect_task, return_exceptions=True)
    database_connection = sqlite3.connect(connectors_dir / "connectors.db")
    persisted_connection_count: int = database_connection.execute(
        "SELECT COUNT(*) FROM provider_connections"
    ).fetchone()[0]
    if commit_failure:
        assert persisted_connection_count == 0
        assert not tuple((connectors_dir / "sessions" / "fake_session").glob("*.journal.json"))
        assert not tuple(
            session_directory
            for session_directory in (connectors_dir / "sessions" / "fake_session").iterdir()
            if session_directory.is_dir() and not session_directory.name.startswith(".")
        )
    else:
        connection_id, session_key = database_connection.execute(
            "SELECT provider_connections.connection_id, provider_credentials.session_key "
            "FROM provider_connections JOIN provider_credentials USING (connection_id)"
        ).fetchone()
        live_session_dir: Path = connectors_dir / "sessions" / "fake_session" / connection_id
        session_marker: str = (live_session_dir / "session.marker").read_text(encoding="utf-8")
        assert session_marker == f"session:{session_key.removeprefix('fake-session-')}"
        assert persisted_connection_count == 1
        assert not tuple((connectors_dir / "sessions" / "fake_session").glob("*.journal.json"))
    database_connection.close()
    await service.close()


@pytest.mark.parametrize(
    ("journal_content", "journal_symlink", "outside_staging_symlink", "outside_root_name"),
    [
        (b"{bad json", False, False, False),
        (b"", True, False, False),
        (b"", False, True, False),
        (b"", False, False, True),
    ],
)
async def test_invalid_or_escaping_journal_fails_without_mutating_session_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    journal_content: bytes,
    journal_symlink: bool,
    outside_staging_symlink: bool,
    outside_root_name: bool,
) -> None:
    """Reject malformed or symlinked journals without changing target bytes or paths."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    session_root: Path = connectors_dir / "sessions" / "fake_session"
    session_root.mkdir(parents=True)
    connection_id: str = str(uuid4())
    live_session_dir: Path = session_root / connection_id
    live_session_dir.mkdir()
    live_marker: Path = live_session_dir / "session.marker"
    live_marker.write_bytes(b"untouched live session")
    journal_path: Path = session_root / f"{connection_id}.journal.json"
    outside_journal: Path = tmp_path / "outside-journal.json"
    outside_staging: Path = tmp_path / "outside-staging"
    staging_symlink: Path | None = None
    if journal_symlink:
        outside_journal.write_bytes(b"external journal bytes")
        journal_path.symlink_to(outside_journal)
    elif outside_staging_symlink:
        outside_staging.mkdir()
        (outside_staging / "session.marker").write_bytes(b"external staging")
        staging_dir_name: str = f".staging-{uuid4()}"
        staging_symlink = session_root / staging_dir_name
        staging_symlink.symlink_to(outside_staging, target_is_directory=True)
        journal: SessionPromotionJournalDAO = SessionPromotionJournalDAO(
            connection_id=connection_id,
            provider_key="fake_session",
            target_credential_version=1,
            mode="fresh",
            staging_dir=staging_dir_name,
            created_at=datetime.now(timezone.utc),
        )
        journal_path.write_text(journal.model_dump_json(), encoding="utf-8")
    elif outside_root_name:
        journal = SessionPromotionJournalDAO(
            connection_id=connection_id,
            provider_key="fake_session",
            target_credential_version=1,
            mode="fresh",
            staging_dir=f".staging-{uuid4()}",
            created_at=datetime.now(timezone.utc),
        )
        unsafe_journal_payload: dict[str, object] = journal.model_dump(mode="json")
        unsafe_journal_payload["staging_dir"] = "../outside-staging"
        journal_path.write_text(json.dumps(unsafe_journal_payload), encoding="utf-8")
    else:
        journal_path.write_bytes(journal_content)
    journal_path_before: str = os.readlink(journal_path) if journal_symlink else journal_path.read_text()

    with pytest.raises(ConnectorSecurityError):
        await service.reconcile_session_journal(connection_id=connection_id, provider_key="fake_session")

    assert live_marker.read_bytes() == b"untouched live session"
    assert (os.readlink(journal_path) if journal_symlink else journal_path.read_text()) == journal_path_before
    if staging_symlink is not None:
        assert staging_symlink.is_symlink()
    if journal_symlink:
        assert outside_journal.read_bytes() == b"external journal bytes"
    if outside_staging_symlink:
        assert (outside_staging / "session.marker").read_bytes() == b"external staging"
    if outside_root_name:
        assert "../outside-staging" in journal_path.read_text(encoding="utf-8")
    await service.close()


async def test_orphan_fresh_journal_without_sqlite_row_rolls_back_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconcile a seeded fresh journal whose connection was never committed."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    sessions_root: Path = connectors_dir / "sessions" / "fake_session"
    sessions_root.mkdir(parents=True)
    connection_id: str = str(uuid4())
    staging_dir_name: str = f".staging-{uuid4()}"
    staging_session_dir: Path = sessions_root / staging_dir_name
    staging_session_dir.mkdir()
    (staging_session_dir / "session.marker").write_text("orphan", encoding="utf-8")
    journal: SessionPromotionJournalDAO = SessionPromotionJournalDAO(
        connection_id=connection_id,
        provider_key="fake_session",
        target_credential_version=1,
        mode="fresh",
        staging_dir=staging_dir_name,
        created_at=datetime.now(timezone.utc),
    )
    journal_path: Path = sessions_root / f"{connection_id}.journal.json"
    journal_path.write_text(journal.model_dump_json(), encoding="utf-8")

    connected_status = await service.connect(
        request=ConnectRequestDAO(connector_id="fake_session", adapter_reference=_ADAPTER_REFERENCE),
        callbacks=FakeSessionCallbacks(),
    )

    assert connected_status.connection_id is not None
    assert not staging_session_dir.exists()
    assert not journal_path.exists()
    assert not (sessions_root / connection_id).exists()
    assert (sessions_root / connected_status.connection_id / "session.marker").is_file()
    await service.close()


async def test_session_journal_reconciliation_refuses_busy_native_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed when another process owns session.lock and preserve live bytes."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    connection_id: str = str(uuid4())
    lock_holder: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(_LOCK_HOLDER),
        "--mode",
        "lock",
        "--locks-dir",
        str(connectors_dir / "locks"),
        "--lock-name",
        f"{connection_id}.session.lock",
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert lock_holder.stdout is not None
        assert await asyncio.wait_for(lock_holder.stdout.readline(), timeout=10.0) == b"locked\n"
        session_root: Path = connectors_dir / "sessions" / "fake_session"
        session_root.mkdir(parents=True)
        live_session_dir: Path = session_root / connection_id
        live_session_dir.mkdir()
        live_marker: Path = live_session_dir / "session.marker"
        live_marker.write_bytes(b"live bytes")
        staging_dir_name: str = f".staging-{uuid4()}"
        staging_session_dir: Path = session_root / staging_dir_name
        staging_session_dir.mkdir()
        journal: SessionPromotionJournalDAO = SessionPromotionJournalDAO(
            connection_id=connection_id,
            provider_key="fake_session",
            target_credential_version=1,
            mode="fresh",
            staging_dir=staging_dir_name,
            created_at=datetime.now(timezone.utc),
        )
        (session_root / f"{connection_id}.journal.json").write_text(
            journal.model_dump_json(), encoding="utf-8"
        )
        with pytest.raises(ConnectorBusyError, match="session_lease_busy"):
            await service.reconcile_session_journal(connection_id=connection_id, provider_key="fake_session")
        assert live_marker.read_bytes() == b"live bytes"
    finally:
        if lock_holder.returncode is None:
            if lock_holder.stdin is not None:
                lock_holder.stdin.write(b"release\n")
                await lock_holder.stdin.drain()
            assert await asyncio.wait_for(lock_holder.wait(), timeout=10.0) == 0
        await service.close()


async def test_session_journal_reconciliation_acquires_uncontended_lease_when_startup_is_slow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never report a free session lease as busy because a loaded host started its flock slowly.

    A blocking caller occupies the event loop for 0.5 s just after the session lease has
    started its ``connector-flock`` worker, as a starved CI runner does. Nobody else holds
    ``session.lock``, so the lease must be acquired and the journal reconciled.
    """
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    connection_id: str = str(uuid4())
    session_root: Path = connectors_dir / "sessions" / "fake_session"
    session_root.mkdir(parents=True)
    staging_dir_name: str = f".staging-{uuid4()}"
    staging_session_dir: Path = session_root / staging_dir_name
    staging_session_dir.mkdir()
    journal_path: Path = session_root / f"{connection_id}.journal.json"
    journal_path.write_text(
        SessionPromotionJournalDAO(
            connection_id=connection_id,
            provider_key="fake_session",
            target_credential_version=1,
            mode="fresh",
            staging_dir=staging_dir_name,
            created_at=datetime.now(timezone.utc),
        ).model_dump_json(),
        encoding="utf-8",
    )
    session_lock_path: Path = connectors_dir / "locks" / f"{connection_id}.session.lock"

    async def occupy_event_loop_once_session_lease_starts() -> None:
        """Block the loop for 0.5 s right after the lease opens its lock file."""
        while not session_lock_path.exists():
            await asyncio.sleep(0)
        time.sleep(0.5)

    occupier: asyncio.Task[None] = asyncio.create_task(occupy_event_loop_once_session_lease_starts())
    try:
        await service.reconcile_session_journal(connection_id=connection_id, provider_key="fake_session")
        await occupier
        assert not journal_path.exists()
        assert not staging_session_dir.exists()
    finally:
        if not occupier.done():
            occupier.cancel()
            await asyncio.gather(occupier, return_exceptions=True)
        await service.close()


@pytest.mark.parametrize("failure_mode", ["auth_error_unconfirmed", "cancel_unconfirmed"])
async def test_unconfirmed_native_close_never_deletes_staging_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """Retain native staging when auth reports failure or cancellation before close confirmation."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    connect_request: ConnectRequestDAO = ConnectRequestDAO(
        connector_id="fake_session",
        adapter_reference=_ADAPTER_REFERENCE,
        config={"fake_failure": failure_mode},
    )
    expected_error: type[BaseException] = (
        asyncio.CancelledError if failure_mode == "cancel_unconfirmed" else ConnectorBusyError
    )
    with pytest.raises(expected_error):
        await service.connect(request=connect_request, callbacks=FakeSessionCallbacks())
    sessions_root: Path = connectors_dir / "sessions" / "fake_session"
    assert len(tuple(sessions_root.glob(".staging-*"))) == 1
    assert not tuple(sessions_root.glob("*.journal.json"))
    await service.close()


@pytest.mark.parametrize(
    "crash_cut_point",
    [
        "journal_written_fresh",
        "staging_promoted_fresh",
        "live_renamed_to_rollback",
        "staging_promoted_reconnect",
        "sqlite_committed",
    ],
)
async def test_session_journal_crash_cut_points_reconcile_seeded_disk_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crash_cut_point: str,
) -> None:
    """Reconcile seeded disk and SQLite states at each native-session promotion cut point."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    sessions_root: Path = connectors_dir / "sessions" / "fake_session"
    sessions_root.mkdir(parents=True)
    connection_id: str = str(uuid4())
    staging_dir_name: str = f".staging-{uuid4()}"
    reconnect_cut_point: bool = crash_cut_point in {
        "live_renamed_to_rollback",
        "staging_promoted_reconnect",
        "sqlite_committed",
    }
    rollback_dir_name: str | None = f".rollback-{uuid4()}" if reconnect_cut_point else None
    staging_session_dir: Path = sessions_root / staging_dir_name
    live_session_dir: Path = sessions_root / connection_id
    rollback_session_dir: Path | None = sessions_root / rollback_dir_name if rollback_dir_name else None
    is_committed: bool = crash_cut_point == "sqlite_committed"
    target_credential_version: int = 1 if is_committed else 2 if rollback_dir_name else 1

    if crash_cut_point in {"journal_written_fresh", "live_renamed_to_rollback"}:
        staging_session_dir.mkdir()
        (staging_session_dir / "session.marker").write_bytes(b"new staging")
    if crash_cut_point in {"staging_promoted_fresh", "staging_promoted_reconnect", "sqlite_committed"}:
        live_session_dir.mkdir()
        (live_session_dir / "session.marker").write_bytes(b"new live")
    if rollback_session_dir is not None and crash_cut_point in {
        "live_renamed_to_rollback",
        "staging_promoted_reconnect",
    }:
        rollback_session_dir.mkdir()
        (rollback_session_dir / "session.marker").write_bytes(b"old live")
    if crash_cut_point == "sqlite_committed":
        initial_status = await service.connect(
            request=ConnectRequestDAO(connector_id="fake_session", adapter_reference=_ADAPTER_REFERENCE),
            callbacks=FakeSessionCallbacks(phone_number="5551112222"),
        )
        assert initial_status.connection_id is not None
        committed_status = await service.connect(
            request=ConnectRequestDAO(
                connector_id="fake_session",
                adapter_reference=_ADAPTER_REFERENCE,
                force_reauth=True,
            ),
            callbacks=FakeSessionCallbacks(phone_number="5553334444"),
        )
        assert committed_status.connection_id == initial_status.connection_id
        connection_id = committed_status.connection_id
        live_session_dir = sessions_root / connection_id
        rollback_dir_name = f".rollback-{uuid4()}"
        rollback_session_dir = sessions_root / rollback_dir_name
        database_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
        target_credential_version = int(
            database_connection.execute(
                "SELECT credential_version FROM provider_connections WHERE connection_id = ?",
                (connection_id,),
            ).fetchone()[0]
        )
        database_connection.close()
        rollback_session_dir.mkdir()
        (rollback_session_dir / "session.marker").write_bytes(b"old live")
    journal: SessionPromotionJournalDAO = SessionPromotionJournalDAO(
        connection_id=connection_id,
        provider_key="fake_session",
        target_credential_version=target_credential_version,
        mode="reconnect" if rollback_dir_name else "fresh",
        staging_dir=staging_dir_name,
        rollback_dir=rollback_dir_name,
        created_at=datetime.now(timezone.utc),
    )
    journal_path: Path = sessions_root / f"{connection_id}.journal.json"
    journal_path.write_text(journal.model_dump_json(), encoding="utf-8")

    await service.reconcile_session_journal(connection_id=connection_id, provider_key="fake_session")

    if is_committed:
        session_fingerprint: str = hashlib.sha256(b"5553334444").hexdigest()
        assert (live_session_dir / "session.marker").read_text(encoding="utf-8") == (
            f"session:{session_fingerprint}"
        )
        rollback_session_dir = sessions_root / str(journal.rollback_dir)
        assert not rollback_session_dir.exists()
        committed_database_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
        session_key: str = committed_database_connection.execute(
            "SELECT session_key FROM provider_credentials WHERE connection_id = ?", (connection_id,)
        ).fetchone()[0]
        committed_database_connection.close()
        assert session_key == f"fake-session-{session_fingerprint}"
        assert (live_session_dir / "session.marker").read_text(encoding="utf-8") == (
            f"session:{session_fingerprint}"
        )
    elif crash_cut_point == "live_renamed_to_rollback":
        assert (live_session_dir / "session.marker").read_bytes() == b"old live"
        assert not staging_session_dir.exists()
    elif crash_cut_point == "staging_promoted_reconnect":
        assert (live_session_dir / "session.marker").read_bytes() == b"old live"
        assert not staging_session_dir.exists()
    else:
        assert not live_session_dir.exists()
        assert not staging_session_dir.exists()
    assert not journal_path.exists()
    await service.close()


async def test_invalid_connection_id_is_rejected_before_lock_or_path_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject traversal-shaped connection IDs before creating locks or reading outside sessions."""
    connectors_dir: Path = tmp_path / "owned" / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    sessions_root: Path = connectors_dir / "sessions" / "fake_session"
    sessions_root.mkdir(parents=True)
    escaped_journal: Path = connectors_dir / "escape.journal.json"
    journal: SessionPromotionJournalDAO = SessionPromotionJournalDAO(
        connection_id=str(uuid4()),
        provider_key="fake_session",
        target_credential_version=1,
        mode="fresh",
        staging_dir=f".staging-{uuid4()}",
        created_at=datetime.now(timezone.utc),
    )
    escaped_journal.write_text(journal.model_dump_json(), encoding="utf-8")
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)

    with pytest.raises(ConnectorSecurityError):
        await service.reconcile_session_journal(connection_id="../../escape", provider_key="fake_session")

    assert escaped_journal.read_text(encoding="utf-8") == journal.model_dump_json()
    assert not (connectors_dir.parent / "escape.lifecycle.lock").exists()
    assert not (connectors_dir.parent / "escape.session.lock").exists()
    assert not (connectors_dir / "connectors.db").exists()
    await service.close()


async def test_rollback_journal_stays_until_safe_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retain a committed reconnect journal when rollback cannot be deleted safely."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    connection_status = await service.connect(
        request=ConnectRequestDAO(connector_id="fake_session", adapter_reference=_ADAPTER_REFERENCE),
        callbacks=FakeSessionCallbacks(phone_number="5551112222"),
    )
    assert connection_status.connection_id is not None
    sessions_root: Path = connectors_dir / "sessions" / "fake_session"
    rollback_dir_name: str = f".rollback-{uuid4()}"
    rollback_session_dir: Path = sessions_root / rollback_dir_name
    outside_rollback: Path = tmp_path / "outside-rollback"
    rollback_is_symlink: bool = os.geteuid() == 0
    if rollback_is_symlink:
        outside_rollback.mkdir()
        (outside_rollback / "session.marker").write_bytes(b"outside session")
        rollback_session_dir.symlink_to(outside_rollback, target_is_directory=True)
    else:
        rollback_session_dir.mkdir()
        protected_child: Path = rollback_session_dir / "protected"
        protected_child.mkdir()
        (protected_child / "locked-file").write_bytes(b"protected")
        os.chmod(protected_child, mode=0o500)
    journal: SessionPromotionJournalDAO = SessionPromotionJournalDAO(
        connection_id=connection_status.connection_id,
        provider_key="fake_session",
        target_credential_version=1,
        mode="reconnect",
        staging_dir=f".staging-{uuid4()}",
        rollback_dir=rollback_dir_name,
        created_at=datetime.now(timezone.utc),
    )
    journal_path: Path = sessions_root / f"{connection_status.connection_id}.journal.json"
    journal_path.write_text(journal.model_dump_json(), encoding="utf-8")

    if rollback_is_symlink:
        with pytest.raises(ConnectorSecurityError, match="session_path_outside_root"):
            await service.reconcile_session_journal(
                connection_id=connection_status.connection_id, provider_key="fake_session"
            )
        assert journal_path.exists()
        assert (outside_rollback / "session.marker").read_bytes() == b"outside session"
        rollback_session_dir.unlink()
        rollback_session_dir.mkdir()
    else:
        await service.reconcile_session_journal(
            connection_id=connection_status.connection_id, provider_key="fake_session"
        )
        assert journal_path.exists()
        os.chmod(protected_child, mode=0o700)
    await service.reconcile_session_journal(
        connection_id=connection_status.connection_id, provider_key="fake_session"
    )
    assert not rollback_session_dir.exists()
    assert not journal_path.exists()
    assert (sessions_root / connection_status.connection_id / "session.marker").is_file()
    await service.close()
