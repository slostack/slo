"""Refresh lifecycle, real process locking and token-generation CAS journeys."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

import aiohttp
import pytest

from src.connectors.dao import (
    ActionPolicyMode,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
)
from src.connectors.errors import (
    ConnectorSecurityError,
    ConnectorNotConnectedError,
    ConnectorReauthRequiredError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import ConnectorAdapter
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from tests.connectors._fakes import FakeOAuthConnector, StubIdentityProvider

_REPO_ROOT: Path = Path(__file__).resolve().parents[2]
_LOCK_HELPER: Path = Path(__file__).with_name("_lock_holder_process.py")
_CONNECTOR_WORKER: Path = Path(__file__).with_name("_connector_worker_process.py")


class ScriptedRefreshConnector(FakeOAuthConnector):
    """Return one scripted refresh result while recording refresh calls."""

    def __init__(self, *, refresh_result: RefreshResultDAO) -> None:
        """Retain a typed refresh result without replacing repository or locks."""
        self._refresh_result: RefreshResultDAO = refresh_result
        self.refresh_call_count: int = 0

    async def refresh(self, *, context: Any) -> RefreshResultDAO:
        """Return the injected result after one observable adapter-boundary call."""
        self.refresh_call_count += 1
        return self._refresh_result


async def _seed_expiring_connection(
    *,
    service: ConnectorService,
    connector_id: str,
    provider_key: str,
    connection_id: str,
    granted_scopes: tuple[str, ...] = ("profile.read", "profile.write"),
) -> None:
    """Seed real matching connection, credential and binding rows for refresh tests."""
    now: datetime = datetime.now(timezone.utc)
    connection: ProviderConnectionDAO = ProviderConnectionDAO(
        connection_id=connection_id,
        provider_key=provider_key,
        account_label="Refresh account",
        account_subject="refresh-subject",
        auth_method=ConnectorAuthMethod.OAUTH_PKCE,
        status=ConnectorStatus.CONNECTED,
        granted_scopes=granted_scopes,
        expires_at=now - timedelta(seconds=10),
        created_at=now,
        updated_at=now,
    )
    credential: ProviderCredentialDAO = ProviderCredentialDAO(
        access_token="old-access-token",
        refresh_token="old-refresh-token",
    )
    binding: ConnectorBindingDAO = ConnectorBindingDAO(
        connector_id=connector_id,
        connection_id=connection_id,
        transport_mode=ConnectorTransportMode.NATIVE,
        adapter_ref="tests.connectors._fakes:FakeOAuthConnector",
        created_at=now,
        updated_at=now,
    )
    await service._repository.commit_connection_atomic(
        connection=connection,
        credential=credential,
        binding=binding,
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )


def _read_connection_rows(*, database_path: Path, connection_id: str) -> tuple[sqlite3.Row, sqlite3.Row]:
    """Read persisted connection and credential generations from a separate SQLite handle."""
    database_connection: sqlite3.Connection = sqlite3.connect(database_path)
    database_connection.row_factory = sqlite3.Row
    try:
        connection_row: sqlite3.Row = database_connection.execute(
            "SELECT * FROM provider_connections WHERE connection_id = ?", (connection_id,)
        ).fetchone()
        credential_row: sqlite3.Row = database_connection.execute(
            "SELECT * FROM provider_credentials WHERE connection_id = ?", (connection_id,)
        ).fetchone()
        return connection_row, credential_row
    finally:
        database_connection.close()


async def test_api_token_refresh_validates_through_adapter_without_oauth_refresh_token(
    tmp_path: Path,
) -> None:
    """Force API_TOKEN validation without transitioning it to reauth for a missing OAuth token."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    connection_id: str = str(uuid4())
    now: datetime = datetime.now(timezone.utc)
    await service._repository.commit_connection_atomic(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="fake_idp",
            account_label="API token account",
            account_subject="api-token-subject",
            auth_method=ConnectorAuthMethod.API_TOKEN,
            status=ConnectorStatus.CONNECTED,
            expires_at=now - timedelta(seconds=10),
            created_at=now,
            updated_at=now,
        ),
        credential=ProviderCredentialDAO(access_token="api-token-without-refresh"),
        binding=ConnectorBindingDAO(
            connector_id="fake_oauth",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            adapter_ref="tests.connectors._fakes:FakeOAuthConnector",
            created_at=now,
            updated_at=now,
        ),
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    binding: Optional[ConnectorBindingDAO] = await service._repository.find_binding(connector_id="fake_oauth")
    assert binding is not None

    class ValidatingApiTokenConnector(FakeOAuthConnector):
        """Record adapter validation without rotating token credentials."""

        def __init__(self) -> None:
            """Initialize the observable validation count."""
            self.validation_count: int = 0

        async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
            """Validate the stored token and return its existing credential unchanged."""
            self.validation_count += 1
            return RefreshResultDAO(credential=context.credential)

    adapter: ValidatingApiTokenConnector = ValidatingApiTokenConnector()
    refreshed_credential: ProviderCredentialDAO = await service._refresher.refresh_if_stale(
        connection_id=connection_id,
        binding=binding,
        adapter=adapter,
        force=True,
    )

    connection_row, credential_row = _read_connection_rows(
        database_path=connectors_dir / "connectors.db", connection_id=connection_id
    )
    assert adapter.validation_count == 1
    assert refreshed_credential.access_token == "api-token-without-refresh"
    assert connection_row["status"] == "connected"
    assert connection_row["credential_version"] == credential_row["credential_version"] == 1
    assert credential_row["access_token"] == "api-token-without-refresh"
    await service.close()


async def test_token_refresher_publishes_rotation_without_security_version_change(tmp_path: Path) -> None:
    """Refresh one expired token and verify persisted matching credential generations."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    connection_id: str = str(uuid4())
    await _seed_expiring_connection(
        service=service,
        connector_id="fake_oauth",
        provider_key="fake_idp",
        connection_id=connection_id,
    )
    binding_option: Optional[ConnectorBindingDAO] = await service._repository.find_binding(
        connector_id="fake_oauth"
    )
    assert binding_option is not None
    binding: ConnectorBindingDAO = binding_option
    adapter: ScriptedRefreshConnector = ScriptedRefreshConnector(
        refresh_result=RefreshResultDAO(
            credential=ProviderCredentialDAO(
                access_token="new-access-token",
                refresh_token=None,
            ),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            granted_scopes=("profile.read", "profile.write"),
        )
    )
    refreshed_credential = await service._refresher.refresh_if_stale(
        connection_id=connection_id,
        binding=binding,
        adapter=adapter,
    )
    connection_row, credential_row = _read_connection_rows(
        database_path=connectors_dir / "connectors.db", connection_id=connection_id
    )
    assert adapter.refresh_call_count == 1
    assert refreshed_credential.access_token == "new-access-token"
    assert refreshed_credential.refresh_token == "old-refresh-token"
    assert connection_row["credential_version"] == credential_row["credential_version"] == 2
    assert connection_row["security_version"] == 1
    assert json.loads(connection_row["granted_scopes_json"]) == ["profile.read", "profile.write"]
    assert credential_row["access_token"] == "new-access-token"
    await service.close()


async def test_token_refresher_marks_reauth_and_preserves_credentials_on_invalid_grant(
    tmp_path: Path,
) -> None:
    """Record invalid_grant only for the still-current generation."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    connection_id: str = str(uuid4())
    await _seed_expiring_connection(
        service=service,
        connector_id="fake_oauth",
        provider_key="fake_idp",
        connection_id=connection_id,
    )
    binding_option: Optional[ConnectorBindingDAO] = await service._repository.find_binding(
        connector_id="fake_oauth"
    )
    assert binding_option is not None
    binding: ConnectorBindingDAO = binding_option

    class InvalidGrantConnector(FakeOAuthConnector):
        """Fail at the third-party adapter boundary with a permanent OAuth error."""

        async def refresh(self, *, context: Any) -> RefreshResultDAO:
            """Raise an invalid_grant equivalent without revealing token values."""
            raise ConnectorReauthRequiredError("invalid_grant")

    with pytest.raises(ConnectorReauthRequiredError, match="invalid_grant"):
        await service._refresher.refresh_if_stale(
            connection_id=connection_id,
            binding=binding,
            adapter=InvalidGrantConnector(),
        )
    connection_row, credential_row = _read_connection_rows(
        database_path=connectors_dir / "connectors.db", connection_id=connection_id
    )
    assert connection_row["status"] == "reauth_required"
    assert connection_row["last_error_code"] == "invalid_grant"
    assert connection_row["security_version"] == 2
    assert connection_row["credential_version"] == credential_row["credential_version"] == 1
    assert credential_row["refresh_token"] == "old-refresh-token"
    await service.close()


async def test_cross_process_refresh_cas_lock_order_and_admission_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Coalesce five refresh callers in two OS processes into one persisted token rotation."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    connection_id: str = str(uuid4())
    await _seed_expiring_connection(
        service=service,
        connector_id="fake_oauth",
        provider_key="fake_idp",
        connection_id=connection_id,
        granted_scopes=("fake.read", "fake.write"),
    )
    binding: Optional[ConnectorBindingDAO] = await service._repository.find_binding(connector_id="fake_oauth")
    assert binding is not None

    async with StubIdentityProvider() as identity_provider:
        monkeypatch.setenv("FAKE_CONNECTOR_IDP_URL", identity_provider.base_url)
        refresh_barrier_dir: Path = tmp_path / "refresh-barrier"
        child_environment: dict[str, str] = {
            **os.environ,
            "PYTHONPATH": str(_REPO_ROOT),
            "SLO_CONNECTORS_DIR": str(connectors_dir),
            "FAKE_CONNECTOR_IDP_URL": identity_provider.base_url,
            "FAKE_CONNECTOR_REFRESH_BARRIER_DIR": str(refresh_barrier_dir),
        }
        monkeypatch.setenv("FAKE_CONNECTOR_REFRESH_BARRIER_DIR", str(refresh_barrier_dir))
        child_process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(_CONNECTOR_WORKER),
            "--operation",
            "refresh",
            "--connectors-dir",
            str(connectors_dir),
            "--barrier-dir",
            str(refresh_barrier_dir),
            "--connector-id",
            "fake_oauth",
            "--account-subject",
            "refresh-subject",
            "--refresh-count",
            "2",
            cwd=str(_REPO_ROOT),
            env=child_environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(10.0):
            while not tuple(refresh_barrier_dir.glob("ready-*")):
                if child_process.returncode is not None:
                    child_stdout, child_stderr = await child_process.communicate()
                    raise AssertionError(
                        "Refresh worker exited before acquiring its process lock: "
                        f"{child_stdout!r}; {child_stderr!r}"
                    )
                await asyncio.sleep(0.01)
        parent_refreshes = [
            service._refresher.refresh_if_stale(
                connection_id=connection_id,
                binding=binding,
                adapter=FakeOAuthConnector(),
            )
            for _ in range(3)
        ]
        refresh_tasks: list[asyncio.Task[ProviderCredentialDAO]] = [
            asyncio.create_task(refresh_coroutine) for refresh_coroutine in parent_refreshes
        ]
        async with asyncio.timeout(10.0):
            while not tuple(refresh_barrier_dir.glob("refresh_started-*")):
                await asyncio.sleep(0.01)
        refresh_barrier_dir.joinpath("release").write_text("release", encoding="utf-8")
        refreshed_credentials: list[ProviderCredentialDAO] = await asyncio.gather(*refresh_tasks)
        child_stdout, child_stderr = await asyncio.wait_for(child_process.communicate(), timeout=20.0)
        assert child_process.returncode == 0, child_stderr.decode("utf-8", errors="replace")
        child_outcome: dict[str, object] = json.loads(child_stdout.decode("utf-8").strip().splitlines()[-1])
        assert child_outcome["outcome"] == "refreshed", child_outcome
        assert child_outcome["credential_version"] == 2
        assert child_outcome["refresh_count"] == 2
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=f"{identity_provider.base_url}/stats") as response:
                provider_stats: dict[str, object] = await response.json()
        assert provider_stats["refresh_grants"] == 1

    connection_row, credential_row = _read_connection_rows(
        database_path=connectors_dir / "connectors.db", connection_id=connection_id
    )
    assert all(credential.credential_version == 2 for credential in refreshed_credentials)
    assert connection_row["credential_version"] == credential_row["credential_version"] == 2
    assert connection_row["security_version"] == 1
    await service.close()


async def test_refresh_lock_order_violation_and_cancelled_flock_settlement(tmp_path: Path) -> None:
    """Reject lock inversion and settle a real cancelled flock waiter without resource leaks."""
    connectors_dir: Path = tmp_path / "connectors"
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    connection_id: str = str(uuid4())
    async with lock_manager.lifecycle_lock(connection_id=connection_id, exclusive=True):
        with pytest.raises(ConnectorSecurityError, match="lock_order_violation"):
            async with lock_manager.provider_lock(provider_key="fake_idp"):
                pytest.fail("Provider lock unexpectedly followed lifecycle lock")

    lock_path: Path = connectors_dir / "locks" / f"{connection_id}.refresh.lock"
    holder_process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(_LOCK_HELPER),
        "--locks-dir",
        str(lock_path.parent),
        "--lock-name",
        lock_path.name,
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert holder_process.stdout is not None
        assert await asyncio.wait_for(holder_process.stdout.readline(), timeout=10.0) == b"locked\n"
        baseline_fd_count: int = len(tuple(Path("/proc/self/fd").iterdir()))
        baseline_worker_ids: tuple[int, ...] = tuple(
            id(worker) for worker in asyncio.all_tasks() if worker.get_name().startswith("connector-lock")
        )

        async def wait_for_refresh_lock() -> None:
            """Block on the process-held refresh lock until the owner cancels."""
            async with lock_manager.refresh_lock(connection_id=connection_id):
                pytest.fail("Subprocess-held refresh lock unexpectedly acquired")

        acquisition_task: asyncio.Task[None] = asyncio.create_task(wait_for_refresh_lock())
        await asyncio.sleep(0)
        acquisition_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await acquisition_task
        assert len(tuple(Path("/proc/self/fd").iterdir())) == baseline_fd_count
        assert (
            tuple(
                id(worker) for worker in asyncio.all_tasks() if worker.get_name().startswith("connector-lock")
            )
            == baseline_worker_ids
        )
        assert holder_process.stdin is not None
        holder_process.stdin.write(b"release\n")
        await holder_process.stdin.drain()
        assert await asyncio.wait_for(holder_process.wait(), timeout=10.0) == 0
        async with lock_manager.refresh_lock(connection_id=connection_id):
            pass
    finally:
        if holder_process.returncode is None:
            if holder_process.stdin is not None:
                holder_process.stdin.write(b"release\n")
                await holder_process.stdin.drain()
            await asyncio.wait_for(holder_process.wait(), timeout=10.0)
