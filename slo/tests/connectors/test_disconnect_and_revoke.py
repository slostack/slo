"""Shared-account disconnect/revoke and close-before-wipe lifecycle journeys."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

import aiohttp
import pytest

from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    AdapterPreparedActionDAO,
    AuthResultDAO,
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
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorSharedAccountError,
    ConnectorTransportError,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from tests.connectors._fakes import (
    FakeOAuthConnector,
    FakeSessionConnector,
    StubIdentityProvider,
)

_CLOSE_STARTED: asyncio.Event = asyncio.Event()


class FakeDriveOAuthConnector(FakeOAuthConnector):
    """Describe a sibling connector sharing the synthetic fake provider account."""

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Return the fake provider's Drive-like connector with an independent identifier."""
        return super().descriptor().model_copy(update={"connector_id": "fake_drive"})


class FakeMailOAuthConnector(FakeOAuthConnector):
    """Describe another sibling connector on the same test OAuth provider."""

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Return capabilities under the sibling binding's connector identifier."""
        return super().descriptor().model_copy(update={"connector_id": "fake_mail"})


class CloseFailureConnector(FakeSessionConnector):
    """Raise on close so the service must retain non-admitting database and session state."""

    async def close(self) -> None:
        """Fail cleanup deliberately before local state can be deleted."""
        raise RuntimeError("close did not complete")


class CloseOrderingSessionConnector(FakeSessionConnector):
    """Assert the native session directory still exists when close runs."""

    async def close(self) -> None:
        """Record close-before-wipe ordering by observing the isolated session directory."""
        connectors_dir: Path = Path(self._connectors_dir())
        session_directory: Path = connectors_dir / "sessions" / "fake_session" / self._connection_id()
        assert session_directory.is_dir()
        connectors_dir.joinpath("close-observed").write_text("closed", encoding="utf-8")

    @staticmethod
    def _connectors_dir() -> str:
        """Read the test connector directory only when closing the adapter."""
        return os.environ["SLO_CONNECTORS_DIR"]

    @staticmethod
    def _connection_id() -> str:
        """Read the seeded target session identifier from the isolated test environment."""
        return os.environ["FAKE_SESSION_CONNECTION_ID"]


class WaitingCloseConnector(FakeSessionConnector):
    """Never confirm native close until its owner cancels the bounded wait."""

    async def close(self) -> None:
        """Remain active until the service's bounded cleanup cancellation arrives."""
        _CLOSE_STARTED.set()
        await asyncio.Future()


async def _build_connector_service(
    *, connectors_dir: Path, close_timeout_seconds: float = 15.0
) -> ConnectorService:
    """Assemble a real repository, lock manager and refresher for a disposable root."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    refresher: ConnectorTokenRefresher = ConnectorTokenRefresher(
        repository=repository,
        lock_manager=lock_manager,
    )
    return ConnectorService(
        repository=repository,
        registry=ConnectorRegistry(),
        lock_manager=lock_manager,
        refresher=refresher,
        close_timeout_seconds=close_timeout_seconds,
    )


async def _seed_shared_connection(
    *,
    service: ConnectorService,
    connection_id: str,
    connector_ids: tuple[str, ...],
    adapter_reference: str,
    uses_local_session_dir: bool,
) -> Optional[Path]:
    """Commit one provider account with sibling bindings and optional real session files."""
    await service._open_repository()
    created_at: datetime = datetime.now(timezone.utc)
    provider_key: str = "fake_session" if uses_local_session_dir else "fake_idp"
    provider_connection: ProviderConnectionDAO = ProviderConnectionDAO(
        connection_id=connection_id,
        provider_key=provider_key,
        account_label="Shared account",
        account_subject="shared-subject",
        auth_method=(
            ConnectorAuthMethod.TDLIB_PHONE if uses_local_session_dir else ConnectorAuthMethod.OAUTH_PKCE
        ),
        status=ConnectorStatus.CONNECTED,
        created_at=created_at,
        updated_at=created_at,
    )
    provider_credential: ProviderCredentialDAO = ProviderCredentialDAO(
        session_key="shared-session-key" if uses_local_session_dir else None,
        access_token=None if uses_local_session_dir else "shared-access-token",
        refresh_token=None if uses_local_session_dir else "shared-refresh-token",
    )
    first_binding: ConnectorBindingDAO = ConnectorBindingDAO(
        connector_id=connector_ids[0],
        connection_id=connection_id,
        transport_mode=ConnectorTransportMode.NATIVE,
        adapter_ref=adapter_reference,
        created_at=created_at,
        updated_at=created_at,
    )
    await service._repository.commit_connection_atomic(
        connection=provider_connection,
        credential=provider_credential,
        binding=first_binding,
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    sibling_adapter_references: dict[str, str] = {
        "fake_drive": "tests.connectors.test_disconnect_and_revoke:FakeDriveOAuthConnector",
        "fake_mail": "tests.connectors.test_disconnect_and_revoke:FakeMailOAuthConnector",
    }
    for connector_id in connector_ids[1:]:
        sibling_binding: ConnectorBindingDAO = ConnectorBindingDAO(
            connector_id=connector_id,
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            adapter_ref=sibling_adapter_references.get(connector_id, adapter_reference),
            created_at=created_at,
            updated_at=created_at,
        )
        await service._repository.upsert_binding_only(
            binding=sibling_binding,
            expected_connection_security_version=provider_connection.security_version,
        )
    if not uses_local_session_dir:
        return None
    session_directory: Path = service._repository.connectors_dir / "sessions" / provider_key / connection_id
    session_directory.mkdir(parents=True, mode=0o700)
    session_directory.joinpath("session.marker").write_text("session bytes", encoding="utf-8")
    return session_directory


def _read_disconnect_rows(*, database_path: Path, connection_id: str) -> tuple[int, int, int, Optional[str]]:
    """Read connection, credential and binding counts plus persisted admission state."""
    database_connection: sqlite3.Connection = sqlite3.connect(database_path)
    try:
        connection_row = database_connection.execute(
            "SELECT status FROM provider_connections WHERE connection_id = ?", (connection_id,)
        ).fetchone()
        credential_count: int = database_connection.execute(
            "SELECT COUNT(*) FROM provider_credentials WHERE connection_id = ?", (connection_id,)
        ).fetchone()[0]
        binding_count: int = database_connection.execute(
            "SELECT COUNT(*) FROM connector_bindings WHERE connection_id = ?", (connection_id,)
        ).fetchone()[0]
        return (
            int(connection_row is not None),
            credential_count,
            binding_count,
            (str(connection_row[0]) if connection_row is not None else None),
        )
    finally:
        database_connection.close()


async def test_disconnect_rejects_symlinked_sessions_root_without_wiping_external_directory(
    tmp_path: Path,
) -> None:
    """Reject a session root symlink and preserve both external files and the connection row."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir()
    service: ConnectorService = await _build_connector_service(connectors_dir=connectors_dir)
    external_sessions_root: Path = tmp_path / "external-sessions"
    external_sessions_root.mkdir()
    (connectors_dir / "sessions").symlink_to(external_sessions_root, target_is_directory=True)
    connection_id: str = str(uuid4())
    external_session_dir_option: Optional[Path] = await _seed_shared_connection(
        service=service,
        connection_id=connection_id,
        connector_ids=("fake_session",),
        adapter_reference="tests.connectors._fakes:FakeSessionConnector",
        uses_local_session_dir=True,
    )
    assert external_session_dir_option is not None
    external_session_dir: Path = external_session_dir_option

    disconnect_result = await service.disconnect(connector_id="fake_session")

    assert not disconnect_result.local_cleanup_completed
    assert disconnect_result.warnings == ("session_path_outside_root",)
    assert external_session_dir.joinpath("session.marker").read_text(encoding="utf-8") == "session bytes"
    assert _read_disconnect_rows(
        database_path=connectors_dir / "connectors.db", connection_id=connection_id
    ) == (1, 1, 1, "reauth_required")
    await service.close()


async def test_shared_disconnect_revoke_cancel_and_close_before_wipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve shared credentials, guard shared revoke, and close sessions before deleting them."""
    oauth_dir: Path = tmp_path / "oauth-connectors"
    oauth_service: ConnectorService = await _build_connector_service(connectors_dir=oauth_dir)
    shared_connection_id: str = str(uuid4())
    await _seed_shared_connection(
        service=oauth_service,
        connection_id=shared_connection_id,
        connector_ids=("fake_oauth", "fake_drive", "fake_mail"),
        adapter_reference="tests.connectors._fakes:FakeOAuthConnector",
        uses_local_session_dir=False,
    )
    removed_binding = await oauth_service.disconnect(connector_id="fake_oauth")
    assert removed_binding.binding_removed and removed_binding.shared_connection_retained
    assert _read_disconnect_rows(
        database_path=oauth_dir / "connectors.db", connection_id=shared_connection_id
    ) == (1, 1, 2, "connected")
    with pytest.raises(ConnectorSharedAccountError, match="shared_account_requires_revoke_shared"):
        await oauth_service.disconnect(connector_id="fake_drive", revoke_remote=True)
    assert _read_disconnect_rows(
        database_path=oauth_dir / "connectors.db", connection_id=shared_connection_id
    ) == (1, 1, 2, "connected")
    async with StubIdentityProvider() as identity_provider:
        monkeypatch.setenv("FAKE_CONNECTOR_IDP_URL", identity_provider.base_url)
        revoked = await oauth_service.disconnect(
            connector_id="fake_drive", revoke_remote=True, revoke_shared_account=True
        )
        assert revoked.connection_deleted and revoked.remote_revoked
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=f"{identity_provider.base_url}/stats") as response:
                assert (await response.json())["revocations"] == 1
    assert _read_disconnect_rows(
        database_path=oauth_dir / "connectors.db", connection_id=shared_connection_id
    ) == (0, 0, 0, None)
    await oauth_service.close()

    session_dir: Path = tmp_path / "session-connectors"
    session_service: ConnectorService = await _build_connector_service(connectors_dir=session_dir)
    session_connection_id: str = str(uuid4())
    native_session_dir_option: Optional[Path] = await _seed_shared_connection(
        service=session_service,
        connection_id=session_connection_id,
        connector_ids=("fake_session",),
        adapter_reference="tests.connectors.test_disconnect_and_revoke:CloseOrderingSessionConnector",
        uses_local_session_dir=True,
    )
    assert native_session_dir_option is not None
    native_session_dir: Path = native_session_dir_option
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(session_dir))
    monkeypatch.setenv("FAKE_SESSION_CONNECTION_ID", session_connection_id)
    disconnected_session = await session_service.disconnect(connector_id="fake_session")
    assert disconnected_session.connection_deleted
    assert (session_dir / "close-observed").read_text(encoding="utf-8") == "closed"
    assert not native_session_dir.exists()
    await session_service.close()

    failure_dir: Path = tmp_path / "failed-close-connectors"
    failure_service: ConnectorService = await _build_connector_service(connectors_dir=failure_dir)
    failure_connection_id: str = str(uuid4())
    failure_session_dir_option: Optional[Path] = await _seed_shared_connection(
        service=failure_service,
        connection_id=failure_connection_id,
        connector_ids=("fake_session",),
        adapter_reference="tests.connectors.test_disconnect_and_revoke:CloseFailureConnector",
        uses_local_session_dir=True,
    )
    assert failure_session_dir_option is not None
    failure_session_dir: Path = failure_session_dir_option
    failed_cleanup = await failure_service.disconnect(connector_id="fake_session")
    assert not failed_cleanup.local_cleanup_completed
    assert failure_session_dir.joinpath("session.marker").read_text(encoding="utf-8") == "session bytes"
    assert _read_disconnect_rows(
        database_path=failure_dir / "connectors.db", connection_id=failure_connection_id
    ) == (1, 1, 1, "reauth_required")
    await failure_service.close()

    cancellation_dir: Path = tmp_path / "cancel-close-connectors"
    cancellation_service: ConnectorService = await _build_connector_service(
        connectors_dir=cancellation_dir,
        close_timeout_seconds=0.05,
    )
    cancellation_connection_id: str = str(uuid4())
    cancellation_session_dir_option: Optional[Path] = await _seed_shared_connection(
        service=cancellation_service,
        connection_id=cancellation_connection_id,
        connector_ids=("fake_session",),
        adapter_reference="tests.connectors.test_disconnect_and_revoke:WaitingCloseConnector",
        uses_local_session_dir=True,
    )
    assert cancellation_session_dir_option is not None
    cancellation_session_dir: Path = cancellation_session_dir_option
    _CLOSE_STARTED.clear()
    disconnect_task: asyncio.Task[object] = asyncio.create_task(
        cancellation_service.disconnect(connector_id="fake_session")
    )
    await asyncio.wait_for(_CLOSE_STARTED.wait(), timeout=2.0)
    disconnect_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disconnect_task
    assert cancellation_session_dir.joinpath("session.marker").read_text(encoding="utf-8") == "session bytes"
    assert _read_disconnect_rows(
        database_path=cancellation_dir / "connectors.db", connection_id=cancellation_connection_id
    ) == (1, 1, 1, "reauth_required")
    await cancellation_service.close()
