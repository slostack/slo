"""Connector service eligibility and lifecycle behavior against real persistence."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit

import aiohttp
import pytest

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.dao import (
    ConnectRequestDAO,
    ActionPolicyMode,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
)
from src.connectors.errors import (
    ConnectorBlockedDecisionError,
    ConnectorDisabledError,
    ConnectorStaleAuthorizationError,
    UnknownConnectorError,
)
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from tests.connectors._fakes import FakeOAuthConnector, StubIdentityProvider

_REPO_ROOT: Path = Path(__file__).resolve().parents[2]
_CONNECTOR_WORKER: Path = Path(__file__).with_name("_connector_worker_process.py")


class LoopbackServiceCallbacks:
    """Complete a local OAuth redirect from the real connector service journey."""

    def __init__(self) -> None:
        """Initialize the manual-response completion flag."""
        self.manual_wait_cancelled: bool = False

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Follow the test IdP redirect into the connector's real callback listener."""
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=presentation.authorize_url, allow_redirects=True) as response:
                assert response.status == 200

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Reject secret input not required by the OAuth test connector."""
        raise AssertionError("Unexpected secret prompt")

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: str | None = None) -> str:
        """Reject text input not required by the OAuth test connector."""
        raise AssertionError("Unexpected text prompt")

    async def wait_for_manual_response(self) -> str:
        """Wait interruptibly until the flow cancels its unused manual callback."""
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.manual_wait_cancelled = True
            raise
        raise AssertionError("Unexpected manual response")


async def _start_connect_process(
    *,
    connectors_dir: Path,
    barrier_dir: Path,
    connector_id: str,
    adapter_ref: str,
    account_subject: str,
    scopes: str = "",
    identity_provider_url: str | None = None,
) -> asyncio.subprocess.Process:
    """Launch an independent connector service process paused at OAuth consent."""
    child_environment: dict[str, str] = {
        **os.environ,
        "PYTHONPATH": str(_REPO_ROOT),
        "SLO_CONNECTORS_DIR": str(connectors_dir),
        "FAKE_CONNECTOR_ACCOUNT_SUBJECT": account_subject,
    }
    if identity_provider_url is not None:
        child_environment["FAKE_CONNECTOR_IDP_URL"] = identity_provider_url
    return await asyncio.create_subprocess_exec(
        sys.executable,
        str(_CONNECTOR_WORKER),
        "--operation",
        "connect",
        "--connectors-dir",
        str(connectors_dir),
        "--barrier-dir",
        str(barrier_dir),
        "--connector-id",
        connector_id,
        "--adapter-ref",
        adapter_ref,
        "--account-subject",
        account_subject,
        "--scopes",
        scopes,
        cwd=str(_REPO_ROOT),
        env=child_environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def _wait_for_process_barrier(*, barrier_dir: Path, process: asyncio.subprocess.Process) -> Path:
    """Wait for one child consent marker with a hard bound and return its path."""
    async with asyncio.timeout(10.0):
        while True:
            ready_paths: list[Path] = list(barrier_dir.glob("ready-*")) if barrier_dir.exists() else []
            if ready_paths:
                return ready_paths[0]
            if process.returncode is not None:
                stdout, stderr = await process.communicate()
                raise AssertionError(
                    "Connector worker exited before its consent barrier: "
                    f"{process.returncode}; stdout={stdout!r}; stderr={stderr!r}"
                )
            await asyncio.sleep(0.01)


async def _read_worker_outcome(*, process: asyncio.subprocess.Process) -> dict[str, object]:
    """Collect one JSON worker outcome line and always reap the child process."""
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20.0)
        assert process.returncode == 0, stderr.decode("utf-8", errors="replace")
        outcome_line: str = stdout.decode("utf-8", errors="replace").strip().splitlines()[-1]
        return json.loads(outcome_line)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.parametrize(
    ("environment_value", "acknowledged_risk", "context", "expected_state"),
    [
        (None, False, "connect", "disabled_by_default"),
        (" 1 ", True, "connect", "disabled_by_default"),
        ("1", False, "connect", "risk_acknowledgement_required"),
        ("1", True, "connect", "blocked_on_decision_2"),
        ("1", False, "runtime", "blocked_on_decision_2"),
    ],
)
async def test_pre_db_eligibility_and_experimental_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    environment_value: str | None,
    acknowledged_risk: bool,
    context: str,
    expected_state: str,
) -> None:
    """Keep eligibility, status and rejected connect paths from creating SQLite state."""
    connectors_dir: Path = tmp_path / "connectors"
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    if environment_value is None:
        monkeypatch.delenv("SLO_CONNECTOR_WHATSAPP_EXPERIMENTAL", raising=False)
    else:
        monkeypatch.setenv("SLO_CONNECTOR_WHATSAPP_EXPERIMENTAL", environment_value)

    report = service.inspect_eligibility(
        connector_id="whatsapp_experimental",
        acknowledged_risk=acknowledged_risk,
        context=context,  # type: ignore[arg-type]
    )
    assert report.state == expected_state
    assert not repository.db_path.exists()

    status_rows = await service.status(connector_id="whatsapp_experimental")
    assert status_rows[0].status == "not_connected"
    expected_status_state: str = (
        "disabled_by_default" if environment_value != "1" else "blocked_on_decision_2"
    )
    assert status_rows[0].blocked_reason == expected_status_state
    assert not repository.db_path.exists()

    with pytest.raises((ConnectorDisabledError, ConnectorBlockedDecisionError)):
        await service.connect(
            request=ConnectRequestDAO(
                connector_id="whatsapp_experimental",
                acknowledged_risk=acknowledged_risk,
            ),
            callbacks=None,  # type: ignore[arg-type]
        )
    assert not repository.db_path.exists()
    await service.close()


async def test_connect_checks_experimental_eligibility_before_blocked_registry_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report missing risk acknowledgement before the experimental decision block."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    monkeypatch.setenv("SLO_CONNECTOR_WHATSAPP_EXPERIMENTAL", "1")
    connect_request: ConnectRequestDAO = ConnectRequestDAO(
        connector_id="whatsapp_experimental",
        acknowledged_risk=False,
    )

    with pytest.raises(ConnectorDisabledError, match="risk_acknowledgement_required"):
        await service.connect(request=connect_request, callbacks=None)  # type: ignore[arg-type]
    assert not service._repository.db_path.exists()

    acknowledged_request: ConnectRequestDAO = connect_request.model_copy(update={"acknowledged_risk": True})
    with pytest.raises(ConnectorBlockedDecisionError, match="blocked_on_decision_2"):
        await service.connect(request=acknowledged_request, callbacks=None)  # type: ignore[arg-type]
    assert not service._repository.db_path.exists()
    await service.close()


async def test_custom_connector_without_database_is_unknown_without_file_creation(tmp_path: Path) -> None:
    """Reject custom connector lookup without opening or creating the database."""
    connectors_dir: Path = tmp_path / "connectors"
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    with pytest.raises(UnknownConnectorError):
        await service.connect(
            request=ConnectRequestDAO(connector_id="missing_custom"),
            callbacks=None,  # type: ignore[arg-type]
        )
    assert not repository.db_path.exists()
    await service.close()


async def test_custom_oauth_connection_and_refresh_persist_real_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connect and refresh a custom adapter through real HTTP, SQLite and lock boundaries."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with StubIdentityProvider() as identity_provider:
        monkeypatch.setenv("FAKE_CONNECTOR_IDP_URL", identity_provider.base_url)
        callbacks: LoopbackServiceCallbacks = LoopbackServiceCallbacks()
        connected_status = await service.connect(
            request=ConnectRequestDAO(
                connector_id="fake_oauth",
                adapter_reference="tests.connectors._fakes:FakeOAuthConnector",
                requested_scopes=("fake.read",),
            ),
            callbacks=callbacks,
        )
        assert connected_status.status == "connected"
        assert connected_status.connection_id is not None
        database_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
        database_connection.row_factory = sqlite3.Row
        connected_connection_row: sqlite3.Row = database_connection.execute(
            "SELECT credential_version, security_version FROM provider_connections WHERE connection_id = ?",
            (connected_status.connection_id,),
        ).fetchone()
        connected_credential_row: sqlite3.Row = database_connection.execute(
            "SELECT credential_version, refresh_token FROM provider_credentials WHERE connection_id = ?",
            (connected_status.connection_id,),
        ).fetchone()
        assert (
            connected_connection_row["credential_version"]
            == connected_credential_row["credential_version"]
            == 1
        )
        assert connected_credential_row["refresh_token"]
        initial_security_version: int = int(connected_connection_row["security_version"])
        assert callbacks.manual_wait_cancelled
        refresh_status = await service.refresh(connector_id="fake_oauth")
        assert refresh_status.status == "connected"
        refreshed_connection_row: sqlite3.Row = database_connection.execute(
            "SELECT credential_version, security_version FROM provider_connections WHERE connection_id = ?",
            (connected_status.connection_id,),
        ).fetchone()
        refreshed_credential_row: sqlite3.Row = database_connection.execute(
            "SELECT credential_version FROM provider_credentials WHERE connection_id = ?",
            (connected_status.connection_id,),
        ).fetchone()
        assert (
            refreshed_connection_row["credential_version"]
            == refreshed_credential_row["credential_version"]
            == 2
        )
        assert refreshed_connection_row["security_version"] == initial_security_version
        database_connection.close()
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=f"{identity_provider.base_url}/stats") as response:
                provider_stats = await response.json()
        assert provider_stats["authorization_grants"] == 1
        assert provider_stats["refresh_grants"] == 1
    reused_status = await service.connect(
        request=ConnectRequestDAO(
            connector_id="fake_oauth",
            requested_scopes=("fake.read",),
        ),
        callbacks=None,  # type: ignore[arg-type]
    )
    assert reused_status.connection_id == connected_status.connection_id
    policy = await service.set_policy(
        connector_id="fake_oauth",
        action_id="fake_read",
        mode=ActionPolicyMode.DENY,
    )
    assert policy.mode is ActionPolicyMode.DENY
    assert await service.list_policies(connector_id="fake_oauth") == [policy]
    database_connection = sqlite3.connect(connectors_dir / "connectors.db")
    persisted_adapter_reference = database_connection.execute(
        "SELECT adapter_ref FROM connector_bindings WHERE connector_id = ?", ("fake_oauth",)
    ).fetchone()[0]
    database_connection.close()
    assert persisted_adapter_reference == "tests.connectors._fakes:FakeOAuthConnector"
    await service.close()


async def test_stale_connect_cas_concurrent_first_connect_and_reuse_races(tmp_path: Path) -> None:
    """Settle connect against disconnect and adopt only compatible same-account first connects."""
    connectors_dir: Path = tmp_path / "connectors"
    barrier_dir: Path = tmp_path / "connect-barrier"
    disconnect_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await disconnect_service._open_repository()
    now: datetime = datetime.now(timezone.utc)
    seeded_connection = ProviderConnectionDAO(
        connection_id=str(uuid4()),
        provider_key="fake_idp",
        account_label="Existing fake account",
        account_subject="same-account",
        auth_method=ConnectorAuthMethod.OAUTH_PKCE,
        status=ConnectorStatus.CONNECTED,
        granted_scopes=("fake.read",),
        created_at=now,
        updated_at=now,
    )
    disconnect_connection_id: str = seeded_connection.connection_id
    seeded_credential = ProviderCredentialDAO(
        access_token="existing-access-token",
        refresh_token="existing-refresh-token",
    )
    seeded_binding = ConnectorBindingDAO(
        connector_id="fake_oauth",
        connection_id=disconnect_connection_id,
        transport_mode=ConnectorTransportMode.NATIVE,
        adapter_ref="tests.connectors._fakes:FakeOAuthConnector",
        created_at=now,
        updated_at=now,
    )
    await disconnect_service._repository.commit_connection_atomic(
        connection=seeded_connection,
        credential=seeded_credential,
        binding=seeded_binding,
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    await disconnect_service.close()

    async with StubIdentityProvider() as identity_provider:
        child_environment = os.environ.copy()
        child_environment.update(
            SLO_CONNECTORS_DIR=str(connectors_dir), FAKE_CONNECTOR_IDP_URL=identity_provider.base_url
        )
        connect_process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(_CONNECTOR_WORKER),
            "--operation",
            "connect",
            "--connectors-dir",
            str(connectors_dir),
            "--barrier-dir",
            str(barrier_dir),
            "--connector-id",
            "fake_oauth",
            "--account-subject",
            "same-account",
            "--scopes",
            "fake.read",
            "--force-reauth",
            cwd=str(_REPO_ROOT),
            env={**child_environment, "PYTHONPATH": str(_REPO_ROOT)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        ready_path: Path = await _wait_for_process_barrier(barrier_dir=barrier_dir, process=connect_process)
        disconnect_service = ConnectorService.build(connectors_dir=connectors_dir)
        disconnected = await disconnect_service.disconnect(connector_id="fake_oauth")
        assert disconnected.connection_deleted
        await disconnect_service.close()
        barrier_dir.joinpath("release").write_text("release", encoding="utf-8")
        stale_outcome: dict[str, object] = await _read_worker_outcome(process=connect_process)
        assert stale_outcome["outcome"] == "error"
        assert stale_outcome["error_code"] == "connection_deleted_during_auth"
        assert ready_path.is_file()
        database_connection = sqlite3.connect(connectors_dir / "connectors.db")
        assert database_connection.execute(
            "SELECT COUNT(*) FROM provider_connections WHERE connection_id = ?", (disconnect_connection_id,)
        ).fetchone() == (0,)
        database_connection.close()

        adoption_barrier_root: Path = tmp_path / "first-connect-barriers"
        first_barrier: Path = adoption_barrier_root / "first"
        second_barrier: Path = adoption_barrier_root / "second"
        first_process = await _start_connect_process(
            connectors_dir=connectors_dir,
            barrier_dir=first_barrier,
            connector_id="fake_oauth",
            adapter_ref="tests.connectors._fakes:FakeOAuthConnector",
            account_subject="same-account",
            scopes="fake.read,fake.write",
            identity_provider_url=identity_provider.base_url,
        )
        second_process = await _start_connect_process(
            connectors_dir=connectors_dir,
            barrier_dir=second_barrier,
            connector_id="fake_drive",
            adapter_ref="tests.connectors._fakes:FakeDriveOAuthConnector",
            account_subject="same-account",
            scopes="fake.read",
            identity_provider_url=identity_provider.base_url,
        )
        await _wait_for_process_barrier(barrier_dir=first_barrier, process=first_process)
        await _wait_for_process_barrier(barrier_dir=second_barrier, process=second_process)
        first_barrier.joinpath("release").write_text("release", encoding="utf-8")
        first_outcome: dict[str, object] = await _read_worker_outcome(process=first_process)
        assert first_outcome["outcome"] == "connected"
        second_barrier.joinpath("release").write_text("release", encoding="utf-8")
        second_outcome: dict[str, object] = await _read_worker_outcome(process=second_process)
        assert second_outcome["outcome"] == "connected", second_outcome
        database_connection = sqlite3.connect(connectors_dir / "connectors.db")
        database_connection.row_factory = sqlite3.Row
        provider_rows: list[sqlite3.Row] = database_connection.execute(
            "SELECT connection_id, granted_scopes_json FROM provider_connections WHERE provider_key = 'fake_idp'"
        ).fetchall()
        binding_rows = database_connection.execute(
            "SELECT connector_id, connection_id FROM connector_bindings ORDER BY connector_id"
        ).fetchall()
        assert len(provider_rows) == 1
        assert [binding_row["connector_id"] for binding_row in binding_rows] == ["fake_drive", "fake_oauth"]
        assert (
            binding_rows[0]["connection_id"]
            == binding_rows[1]["connection_id"]
            == provider_rows[0]["connection_id"]
        )
        assert set(json.loads(provider_rows[0]["granted_scopes_json"])) == {"fake.read", "fake.write"}
        policy_process = await _start_connect_process(
            connectors_dir=connectors_dir,
            barrier_dir=tmp_path / "policy-process",
            connector_id="fake_drive",
            adapter_ref="tests.connectors._fakes:FakeDriveOAuthConnector",
            account_subject="same-account",
            identity_provider_url=identity_provider.base_url,
        )
        policy_outcome = await _read_worker_outcome(process=policy_process)
        assert policy_outcome["outcome"] == "connected"
        database_connection.close()
        cleanup_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        await cleanup_service.disconnect(connector_id="fake_drive")
        await cleanup_service.disconnect(connector_id="fake_oauth")
        await cleanup_service.close()

        mismatch_barrier_root: Path = tmp_path / "identity-mismatch-barriers"
        first_identity_barrier: Path = mismatch_barrier_root / "first"
        second_identity_barrier: Path = mismatch_barrier_root / "second"
        first_identity_process = await _start_connect_process(
            connectors_dir=connectors_dir,
            barrier_dir=first_identity_barrier,
            connector_id="fake_oauth",
            adapter_ref="tests.connectors._fakes:FakeOAuthConnector",
            account_subject="first-account",
            scopes="fake.read",
            identity_provider_url=identity_provider.base_url,
        )
        second_identity_process = await _start_connect_process(
            connectors_dir=connectors_dir,
            barrier_dir=second_identity_barrier,
            connector_id="fake_drive",
            adapter_ref="tests.connectors._fakes:FakeDriveOAuthConnector",
            account_subject="different-account",
            scopes="fake.read",
            identity_provider_url=identity_provider.base_url,
        )
        await _wait_for_process_barrier(barrier_dir=first_identity_barrier, process=first_identity_process)
        await _wait_for_process_barrier(barrier_dir=second_identity_barrier, process=second_identity_process)
        first_identity_barrier.joinpath("release").write_text("release", encoding="utf-8")
        assert (await _read_worker_outcome(process=first_identity_process))["outcome"] == "connected"
        second_identity_barrier.joinpath("release").write_text("release", encoding="utf-8")
        identity_mismatch_outcome: dict[str, object] = await _read_worker_outcome(
            process=second_identity_process
        )
        assert identity_mismatch_outcome["error_code"] == "account_identity_mismatch"
