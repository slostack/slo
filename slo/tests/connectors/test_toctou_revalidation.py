"""Real-SQLite action recovery and dispatch-admission checks."""

from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional
from uuid import uuid4

import pytest

from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    ActionPolicyMode,
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    AuthResultDAO,
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    PreparedActionDAO,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
    canonical_json_bytes,
)
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.errors import (
    ConnectorError,
    ConnectorStaleAuthorizationError,
    ConnectorUncertainWriteError,
)
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConfirmationGateHolder,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import AuthCallbacksProtocol, ConnectorAdapter
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService


class RecoveryConnector:
    """Write adapter that records recovery handles in the execution context."""

    def __init__(self) -> None:
        """Start without execution observations or a paused provider refresh."""
        self.execution_context: Optional[ConnectorExecutionContextDAO] = None
        self.executed_action_ids: list[str] = []
        self.refresh_started: asyncio.Event = asyncio.Event()
        self.refresh_released: Optional[asyncio.Event] = None
        self.discovered_actions: tuple[ConnectorActionSpecDAO, ...] = ()
        self.discovery_started: asyncio.Event = asyncio.Event()
        self.discovery_released: Optional[asyncio.Event] = None
        self.refresh_error: Optional[ConnectorError] = None

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Describe one synthetic connector used by the real SQLite journey."""
        return ConnectorDescriptorDAO(
            connector_id="recovery_connector",
            display_name="Recovery connector",
            provider_key="recovery_provider",
            supported_auth_methods=(ConnectorAuthMethod.API_TOKEN,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Declare one allowed write and one cancelled write."""
        schema: dict[str, object] = {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        }
        write_actions: tuple[ConnectorActionSpecDAO, ...] = tuple(
            ConnectorActionSpecDAO(
                action_id=action_id,
                description="Write one value.",
                action_class=ConnectorActionClass.MUTATING,
                input_json_schema=schema,
            )
            for action_id in ("write_uncertain", "write_cancelled")
        )
        read_action: ConnectorActionSpecDAO = ConnectorActionSpecDAO(
            action_id="read_value",
            description="Read one value with the admitted credential generation.",
            action_class=ConnectorActionClass.READ,
            input_json_schema=schema,
        )
        return (*write_actions, read_action)

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Reject authentication because the test begins with committed SQLite state."""
        raise NotImplementedError

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Return a rotated token, optionally pausing while another process changes state."""
        self.refresh_started.set()
        if self.refresh_released is not None:
            await self.refresh_released.wait()
        if self.refresh_error is not None:
            raise self.refresh_error
        return RefreshResultDAO(
            credential=ProviderCredentialDAO(
                access_token="refreshed-recovery-token", refresh_token="recovery-refresh-token"
            ),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Perform no remote revocation for this local fixture."""
        return None

    async def discover_actions(
        self, *, context: ConnectorExecutionContextDAO
    ) -> tuple[ConnectorActionSpecDAO, ...]:
        """Return the scripted provider declarations, optionally pausing mid-discovery."""
        self.discovery_started.set()
        if self.discovery_released is not None:
            await self.discovery_released.wait()
        return self.discovered_actions

    async def prepare_action(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Mapping[str, object],
    ) -> AdapterPreparedActionDAO:
        """Freeze the arguments in one confirmation preview."""
        arguments_json: str = canonical_json_bytes(value=dict(arguments)).decode("utf-8")
        preview: ActionConfirmationPreviewDAO = ActionConfirmationPreviewDAO(
            headline="Confirm synthetic write",
            target_fields=(),
            content_sections=(),
            total_chars=len("Confirm synthetic write"),
            total_bytes=len("Confirm synthetic write".encode("utf-8")),
        )
        return AdapterPreparedActionDAO(
            connector_id="recovery_connector",
            action_id=action_id,
            canonical_arguments_json=arguments_json,
            wire_plan_json=arguments_json,
            confirmation_preview=preview,
            audit_summary_redacted="Synthetic write",
        )

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Record the provider handle, then fail or cancel before returning a result."""
        self.execution_context = context
        self.executed_action_ids.append(action_id)
        if action_id == "read_value":
            return ConnectorActionResultDAO(
                connector_id="recovery_connector",
                action_id=action_id,
                summary="Read with admitted credential.",
                data={"credential_version": context.credential.credential_version},
            )
        context.reconciliation_ids["provider_operation_id"] = f"operation-{action_id}"
        if action_id == "write_cancelled":
            raise asyncio.CancelledError
        raise ConnectorUncertainWriteError("write_outcome_unknown")

    async def close(self) -> None:
        """Release no resources because the fixture adapter owns no client."""
        return None


class RecoveryConnectorRegistry(ConnectorRegistry):
    """Resolve the injected synthetic adapter through the service registry seam."""

    def __init__(self, *, adapter: RecoveryConnector) -> None:
        """Retain the adapter used by the SQLite-backed service."""
        self._adapter: RecoveryConnector = adapter

    def get_builtin_descriptor(self, *, connector_id: str) -> ConnectorDescriptorDAO:
        """Return the synthetic descriptor and delegate every other connector."""
        if connector_id == "recovery_connector":
            return self._adapter.descriptor()
        return super().get_builtin_descriptor(connector_id=connector_id)

    def resolve(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str] = None,
        config: Optional[Mapping[str, object]] = None,
    ) -> ConnectorAdapter:
        """Return the injected adapter only for its registered connector."""
        if connector_id == "recovery_connector":
            return self._adapter
        return super().resolve(connector_id=connector_id, adapter_ref=adapter_ref, config=config)

    def builtin_names(self) -> tuple[str, ...]:
        """Include the synthetic identifier in stable registered connector names."""
        return tuple(sorted((*super().builtin_names(), "recovery_connector")))


async def _build_recovery_service(
    *,
    connectors_dir: Path,
    lock_manager: Optional[ConnectorLockManager] = None,
    expiring_oauth: bool = False,
) -> tuple[ConnectorService, RecoveryConnector]:
    """Commit one real SQLite binding and configure its mutation policy.

    Args:
        connectors_dir (Path): Disposable connector root for this test.
        lock_manager (Optional[ConnectorLockManager]): Injected lock owner. Defaults to a real manager.
        expiring_oauth (bool): Seed an expired OAuth credential that must refresh. Defaults to ``False``.
    """
    adapter: RecoveryConnector = RecoveryConnector()
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    service_lock_manager: ConnectorLockManager = lock_manager or ConnectorLockManager(
        locks_dir=connectors_dir / "locks"
    )
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=RecoveryConnectorRegistry(adapter=adapter),
        lock_manager=service_lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=service_lock_manager),
    )
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    await repository.open()
    await repository.commit_connection_atomic(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="recovery_provider",
            account_label="Recovery account",
            auth_method=ConnectorAuthMethod.OAUTH_PKCE if expiring_oauth else ConnectorAuthMethod.API_TOKEN,
            status=ConnectorStatus.CONNECTED,
            granted_scopes=("recovery.read",) if expiring_oauth else (),
            expires_at=now - timedelta(minutes=5) if expiring_oauth else None,
            created_at=now,
            updated_at=now,
        ),
        credential=ProviderCredentialDAO(
            access_token="recovery-secret-token",
            refresh_token="recovery-refresh-token" if expiring_oauth else None,
        ),
        binding=ConnectorBindingDAO(
            connector_id="recovery_connector",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            adapter_ref="tests.connectors.test_toctou_revalidation:RecoveryConnector",
            cached_actions=adapter.actions(),
            created_at=now,
            updated_at=now,
        ),
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    await service.set_policy(
        connector_id="recovery_connector",
        action_id="*mutating",
        mode=ActionPolicyMode.ALLOW,
    )
    return service, adapter


@pytest.mark.parametrize(
    ("action_id", "cancel_after_dispatch", "expected_outcome"),
    [
        ("write_uncertain", False, "uncertain"),
        ("write_cancelled", True, "uncertain"),
    ],
)
async def test_execution_context_recovery_handles_reach_audit_on_failure_and_cancel(
    *,
    tmp_path: Path,
    action_id: str,
    cancel_after_dispatch: bool,
    expected_outcome: str,
) -> None:
    """Persist adapter-collected context handles even when no exception/result carries them."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService
    adapter: RecoveryConnector
    service, adapter = await _build_recovery_service(connectors_dir=connectors_dir)
    action_request: ConnectorActionRequestDAO = ConnectorActionRequestDAO(
        connector_id="recovery_connector",
        action_id=action_id,
        tool_call_id=f"call-{action_id}",
        arguments={"value": "written once"},
    )
    try:
        if cancel_after_dispatch:
            with pytest.raises(asyncio.CancelledError):
                await service.execute_action(request=action_request)
        else:
            with pytest.raises(ConnectorUncertainWriteError, match="write_outcome_unknown") as error_info:
                await service.execute_action(request=action_request)
            assert getattr(error_info.value, "reconciliation_ids", {}) == {
                "provider_operation_id": f"operation-{action_id}"
            }

        assert adapter.execution_context is not None
        assert adapter.execution_context.reconciliation_ids == {
            "provider_operation_id": f"operation-{action_id}"
        }
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            audit_rows: list[tuple[str, str]] = database.execute(
                "SELECT outcome, summary_redacted FROM action_audit_log WHERE action_id = ?",
                (action_id,),
            ).fetchall()
        assert len(audit_rows) == 1
        assert audit_rows[0][0] == expected_outcome
        assert f'"provider_operation_id":"operation-{action_id}"' in audit_rows[0][1]
    finally:
        await service.close()


async def test_refresh_transport_error_before_dispatch_audits_failed_and_preserves_typed_error(
    tmp_path: Path,
) -> None:
    """A provider refresh failure is audited as failed, re-raised with its class, and never dispatches."""
    from src.connectors.errors import ConnectorTransportError

    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService
    adapter: RecoveryConnector
    service, adapter = await _build_recovery_service(connectors_dir=connectors_dir, expiring_oauth=True)
    adapter.refresh_error = ConnectorTransportError("refresh_unavailable recovery-refresh-token")
    try:
        with pytest.raises(ConnectorTransportError) as error_info:
            await service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="recovery_connector",
                    action_id="read_value",
                    tool_call_id="call-refresh-error",
                    arguments={"value": "refresh"},
                )
            )
        assert "recovery-refresh-token" not in str(error_info.value)
        assert adapter.executed_action_ids == []
        assert _audit_decisions(connectors_dir=connectors_dir, action_id="read_value") == [
            ("allowed", "failed")
        ]
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            (summary,) = database.execute(
                "SELECT summary_redacted FROM action_audit_log WHERE action_id = 'read_value'"
            ).fetchone()
        assert "recovery-refresh-token" not in summary
    finally:
        await service.close()


def _binding_generation(*, connectors_dir: Path) -> tuple[int, str]:
    """Read the persisted binding security version and cached action JSON."""
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        binding_row: tuple[int, str] = database.execute(
            "SELECT security_version, cached_actions_json FROM connector_bindings WHERE connector_id = ?",
            ("recovery_connector",),
        ).fetchone()
    return binding_row


async def test_refresh_actions_publishes_redacted_bounded_declarations_and_invalidates_approvals(
    tmp_path: Path,
) -> None:
    """Publish sanitized discovery with a binding security bump; unsupported schemas publish nothing."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService
    adapter: RecoveryConnector
    service, adapter = await _build_recovery_service(connectors_dir=connectors_dir)
    initial_version, initial_actions_json = _binding_generation(connectors_dir=connectors_dir)
    schema: dict[str, object] = {"type": "object", "properties": {}, "additionalProperties": False}
    adapter.discovered_actions = (
        ConnectorActionSpecDAO(
            action_id="read_discovered",
            description="Discovered with recovery-secret-token inside its description.",
            action_class=ConnectorActionClass.READ,
            input_json_schema=schema,
        ),
    )
    try:
        published_actions: tuple[ConnectorActionSpecDAO, ...] = await service.refresh_actions(
            connector_id="recovery_connector"
        )
        assert [action.action_id for action in published_actions] == ["read_discovered"]
        assert "recovery-secret-token" not in published_actions[0].description
        published_version, published_actions_json = _binding_generation(connectors_dir=connectors_dir)
        assert published_version == initial_version + 1
        assert "read_discovered" in published_actions_json
        assert "recovery-secret-token" not in published_actions_json

        adapter.discovered_actions = (
            ConnectorActionSpecDAO(
                action_id="read_unsupported",
                description="Uses an unsupported composition keyword.",
                action_class=ConnectorActionClass.READ,
                input_json_schema={"type": "object", "properties": {}, "allOf": []},
            ),
        )
        with pytest.raises(ConnectorError, match="unsupported_input_schema"):
            await service.refresh_actions(connector_id="recovery_connector")
        assert _binding_generation(connectors_dir=connectors_dir) == (
            published_version,
            published_actions_json,
        )
        assert initial_actions_json != published_actions_json
    finally:
        await service.close()


async def test_refresh_actions_rejects_publication_after_concurrent_security_change(tmp_path: Path) -> None:
    """Refuse to publish discovery observed under an older connection generation."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService
    adapter: RecoveryConnector
    service, adapter = await _build_recovery_service(connectors_dir=connectors_dir)
    adapter.discovered_actions = adapter.actions()
    adapter.discovery_released = asyncio.Event()
    before_version, before_actions_json = _binding_generation(connectors_dir=connectors_dir)
    refresh_task: asyncio.Task[tuple[ConnectorActionSpecDAO, ...]] = asyncio.create_task(
        service.refresh_actions(connector_id="recovery_connector")
    )
    try:
        async with asyncio.timeout(10.0):
            await adapter.discovery_started.wait()
        publisher: asyncio.subprocess.Process = await _start_publisher(
            connectors_dir=connectors_dir, mode="security_refresh", hold=False
        )
        await _finish_publisher(publisher=publisher)
        adapter.discovery_released.set()
        with pytest.raises(ConnectorStaleAuthorizationError):
            async with asyncio.timeout(10.0):
                await refresh_task
        assert _binding_generation(connectors_dir=connectors_dir) == (before_version, before_actions_json)
    finally:
        adapter.discovery_released.set()
        await service.close()


_REPO_ROOT: Path = Path(__file__).resolve().parents[2]
PublisherMode = Literal["token_rotation", "security_refresh", "policy_deny", "disconnect"]


class AdmissionSignalLockManager(ConnectorLockManager):
    """Real flock lock manager that reports when dispatch admission requests lifecycle SH."""

    def __init__(self, *, locks_dir: Path) -> None:
        """Bind real lock files and an observable shared-admission request."""
        super().__init__(locks_dir=locks_dir)
        self.shared_admission_requested: asyncio.Event = asyncio.Event()

    @asynccontextmanager
    async def lifecycle_lock(self, *, connection_id: str, exclusive: bool) -> AsyncIterator[None]:
        """Signal a shared admission request, then hold the real cross-process lifecycle lock."""
        if not exclusive:
            self.shared_admission_requested.set()
        async with super().lifecycle_lock(connection_id=connection_id, exclusive=exclusive):
            yield


class ProcessPublishingApprovalGate:
    """Approve only after an independent OS process has changed committed connector state."""

    is_interactive: bool = True

    def __init__(self, *, connectors_dir: Path, mode: PublisherMode) -> None:
        """Retain the connector root and publication run while the operator is deciding."""
        self._connectors_dir: Path = connectors_dir
        self._mode: PublisherMode = mode
        self.requests: list[ActionConfirmationRequestDAO] = []

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Run the publisher to completion during Stage B, then approve the exact request."""
        self.requests.append(request)
        publisher: asyncio.subprocess.Process = await _start_publisher(
            connectors_dir=self._connectors_dir, mode=self._mode, hold=False
        )
        await _finish_publisher(publisher=publisher)
        return ApprovalResultDAO(
            confirmation_id=request.confirmation_id,
            tool_call_id=request.tool_call_id,
            payload_sha256=request.payload_sha256,
            authorization_fingerprint=request.authorization_fingerprint,
            approved=True,
            decision_reason="user_approved",
        )

    async def cancel_all(self, *, reason: str) -> None:
        """Own no queued waiters in this single-request gate."""
        return None

    async def close(self) -> None:
        """Own no resources in this single-request gate."""
        return None


async def _start_publisher(
    *, connectors_dir: Path, mode: PublisherMode, hold: bool
) -> asyncio.subprocess.Process:
    """Launch this module as an independent connector-state publisher process."""
    publisher_arguments: list[str] = [
        sys.executable,
        "-m",
        "tests.connectors.test_toctou_revalidation",
        "--connectors-dir",
        str(connectors_dir),
        "--mode",
        mode,
    ]
    if hold:
        publisher_arguments.append("--hold")
    return await asyncio.create_subprocess_exec(
        *publisher_arguments,
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def _read_publisher_line(*, publisher: asyncio.subprocess.Process, expected: str) -> None:
    """Wait for one publisher protocol line within a bounded deadline."""
    assert publisher.stdout is not None
    async with asyncio.timeout(20.0):
        line: bytes = await publisher.stdout.readline()
    if line.decode("utf-8").strip() != expected:
        _stdout, stderr = await publisher.communicate()
        raise AssertionError(f"publisher did not report {expected}: {line!r}; {stderr!r}")


async def _finish_publisher(*, publisher: asyncio.subprocess.Process) -> None:
    """Join a publisher and require its successful publication."""
    async with asyncio.timeout(20.0):
        stdout, stderr = await publisher.communicate()
    assert publisher.returncode == 0, stderr.decode("utf-8", errors="replace")
    assert stdout.decode("utf-8").strip().splitlines()[-1] == "published"


def _audit_decisions(*, connectors_dir: Path, action_id: str) -> list[tuple[str, str]]:
    """Read persisted audit decisions and outcomes for one action."""
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        return database.execute(
            "SELECT decision, outcome FROM action_audit_log WHERE action_id = ? ORDER BY created_at",
            (action_id,),
        ).fetchall()


@pytest.mark.parametrize("mode", ["security_refresh", "token_rotation"])
async def test_cross_process_toctou_refresh_exclusion_and_admission_cutoff(
    *, tmp_path: Path, mode: PublisherMode
) -> None:
    """Reject admission when another process publishes under lifecycle EX after context load."""
    connectors_dir: Path = tmp_path / "connectors"
    lock_manager: AdmissionSignalLockManager = AdmissionSignalLockManager(locks_dir=connectors_dir / "locks")
    service: ConnectorService
    adapter: RecoveryConnector
    service, adapter = await _build_recovery_service(connectors_dir=connectors_dir, lock_manager=lock_manager)
    publisher: asyncio.subprocess.Process = await _start_publisher(
        connectors_dir=connectors_dir, mode=mode, hold=True
    )
    try:
        await _read_publisher_line(publisher=publisher, expected="locked")
        action_task: asyncio.Task[ConnectorActionResultDAO] = asyncio.create_task(
            service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="recovery_connector",
                    action_id="read_value",
                    tool_call_id=f"call-race-{mode}",
                    arguments={"value": "race"},
                )
            )
        )
        async with asyncio.timeout(10.0):
            await lock_manager.shared_admission_requested.wait()
        assert publisher.stdin is not None
        publisher.stdin.write(b"publish\n")
        await publisher.stdin.drain()
        await _finish_publisher(publisher=publisher)

        with pytest.raises(ConnectorStaleAuthorizationError):
            async with asyncio.timeout(10.0):
                await action_task
        assert adapter.executed_action_ids == []
        assert _audit_decisions(connectors_dir=connectors_dir, action_id="read_value") == [
            ("denied_stale", "blocked")
        ]
    finally:
        if publisher.returncode is None:
            publisher.kill()
            await publisher.wait()
        await service.close()


@pytest.mark.parametrize(
    ("mode", "expected_outcome"),
    [("policy_deny", "denied_stale"), ("token_rotation", "succeeded")],
)
async def test_cross_process_stage_b_policy_flip_rejects_and_token_rotation_preserves_approval(
    *, tmp_path: Path, mode: PublisherMode, expected_outcome: str
) -> None:
    """Revalidate after approval: security changes reject, token-only refresh dispatches the new generation."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService
    adapter: RecoveryConnector
    service, adapter = await _build_recovery_service(connectors_dir=connectors_dir)
    await service.set_policy(
        connector_id="recovery_connector", action_id="read_value", mode=ActionPolicyMode.CONFIRM
    )
    approval_gate: ProcessPublishingApprovalGate = ProcessPublishingApprovalGate(
        connectors_dir=connectors_dir, mode=mode
    )
    request: ConnectorActionRequestDAO = ConnectorActionRequestDAO(
        connector_id="recovery_connector",
        action_id="read_value",
        tool_call_id=f"call-stage-b-{mode}",
        arguments={"value": "confirm"},
    )
    try:
        if expected_outcome == "denied_stale":
            with pytest.raises(ConnectorStaleAuthorizationError):
                await service.execute_action(
                    request=request, gate_holder=ConfirmationGateHolder(gate=approval_gate)
                )
            assert adapter.executed_action_ids == []
            assert _audit_decisions(connectors_dir=connectors_dir, action_id="read_value") == [
                ("denied_stale", "blocked")
            ]
            return
        result: ConnectorActionResultDAO = await service.execute_action(
            request=request, gate_holder=ConfirmationGateHolder(gate=approval_gate)
        )
        assert len(approval_gate.requests) == 1
        assert adapter.executed_action_ids == ["read_value"]
        assert result.data == {"credential_version": 2}
        assert _audit_decisions(connectors_dir=connectors_dir, action_id="read_value") == [
            ("confirmed", "succeeded")
        ]
    finally:
        await service.close()


async def test_cross_process_disconnect_during_refresh_cannot_resurrect_connection(tmp_path: Path) -> None:
    """Keep a disconnected connection deleted when a paused refresh later tries to publish."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService
    adapter: RecoveryConnector
    service, adapter = await _build_recovery_service(connectors_dir=connectors_dir, expiring_oauth=True)
    adapter.refresh_released = asyncio.Event()
    action_task: asyncio.Task[ConnectorActionResultDAO] = asyncio.create_task(
        service.execute_action(
            request=ConnectorActionRequestDAO(
                connector_id="recovery_connector",
                action_id="read_value",
                tool_call_id="call-disconnect-refresh-race",
                arguments={"value": "refresh"},
            )
        )
    )
    try:
        async with asyncio.timeout(10.0):
            await adapter.refresh_started.wait()
        publisher: asyncio.subprocess.Process = await _start_publisher(
            connectors_dir=connectors_dir, mode="disconnect", hold=False
        )
        await _finish_publisher(publisher=publisher)
        adapter.refresh_released.set()

        with pytest.raises(ConnectorError):
            async with asyncio.timeout(10.0):
                await action_task
        assert adapter.executed_action_ids == []
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            assert database.execute("SELECT COUNT(*) FROM provider_connections").fetchone() == (0,)
            assert database.execute("SELECT COUNT(*) FROM provider_credentials").fetchone() == (0,)
            assert database.execute("SELECT COUNT(*) FROM connector_bindings").fetchone() == (0,)
    finally:
        adapter.refresh_released.set()
        await service.close()


async def _publish_connector_change(*, connectors_dir: Path, mode: PublisherMode, hold: bool) -> None:
    """Change committed connector state from this independent process using production owners."""
    if mode in {"policy_deny", "disconnect"}:
        connector_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            if mode == "policy_deny":
                await connector_service.set_policy(
                    connector_id="recovery_connector", action_id="read_value", mode=ActionPolicyMode.DENY
                )
            else:
                await connector_service.disconnect(connector_id="recovery_connector")
        finally:
            await connector_service.close()
        print("published", flush=True)
        return
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    await repository.open()
    try:
        binding: Optional[ConnectorBindingDAO] = await repository.find_binding(
            connector_id="recovery_connector"
        )
        assert binding is not None
        async with lock_manager.refresh_lock(connection_id=binding.connection_id):
            async with lock_manager.lifecycle_lock(connection_id=binding.connection_id, exclusive=True):
                if hold:
                    print("locked", flush=True)
                    await asyncio.to_thread(sys.stdin.readline)
                connection, _credential = await repository.find_connection_and_credential_atomic(
                    connection_id=binding.connection_id
                )
                assert connection is not None
                await repository.commit_refresh_cas(
                    connection_id=connection.connection_id,
                    expected_security_version=connection.security_version,
                    expected_credential_version=connection.credential_version,
                    credential=ProviderCredentialDAO(access_token=f"published-{mode}-token"),
                    expires_at=None,
                    granted_scopes=(
                        ("recovery.changed",) if mode == "security_refresh" else connection.granted_scopes
                    ),
                    account_subject=None,
                    account_label=None,
                    increment_security_version=mode == "security_refresh",
                )
    finally:
        await repository.close()
    print("published", flush=True)


if __name__ == "__main__":
    publisher_parser: argparse.ArgumentParser = argparse.ArgumentParser()
    publisher_parser.add_argument("--connectors-dir", type=Path, required=True)
    publisher_parser.add_argument(
        "--mode", choices=("token_rotation", "security_refresh", "policy_deny", "disconnect"), required=True
    )
    publisher_parser.add_argument("--hold", action="store_true")
    publisher_arguments: argparse.Namespace = publisher_parser.parse_args()
    asyncio.run(
        _publish_connector_change(
            connectors_dir=publisher_arguments.connectors_dir,
            mode=publisher_arguments.mode,
            hold=publisher_arguments.hold,
        )
    )
