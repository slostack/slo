"""Small test factories using the existing foundation DAOs, never a custom runner."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from src.connectors.dao import (
    AdapterPreparedActionDAO,
    PreparedActionDAO,
    ConnectorExecutionContextDAO,
    canonical_json_bytes,
)
from tests.connectors.test_google_auth import build_google_context
from src.connectors.adapters.google_drive_docs.dao import SCOPE_DRIVE_FILE


def drive_context(*, scopes: tuple[str, ...] = (SCOPE_DRIVE_FILE,)) -> ConnectorExecutionContextDAO:
    """Build coherent protocol input; SQLite lifecycle journeys construct actual stored contexts."""
    context = build_google_context()
    return ConnectorExecutionContextDAO(
        connection=context.connection.model_copy(update={"granted_scopes": scopes}),
        credential=context.credential,
        binding=context.binding.model_copy(update={"connector_id": "google_drive_docs"}),
    )


def finalize(*, prepared: AdapterPreparedActionDAO) -> PreparedActionDAO:
    """Exercise the real foundation digest contract without claiming permission approval."""
    digest = hashlib.sha256(
        canonical_json_bytes(
            value=(
                prepared.connector_id,
                prepared.action_id,
                prepared.canonical_arguments_json,
                prepared.wire_plan_json,
                prepared.wire_plan_steps,
                prepared.confirmation_preview,
            )
        )
    ).hexdigest()
    return PreparedActionDAO(
        **prepared.model_dump(), authorization_fingerprint="0" * 64, payload_sha256=digest
    )


from src.connectors.registry import ConnectorRegistry
from src.connectors.protocol import ConnectorAdapter
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.connectors.locks import ConnectorLockManager
from src.connectors.auth.refresher import ConnectorTokenRefresher


class LocalDriveRegistry(ConnectorRegistry):
    """Inject only the local Drive HTTP adapter while keeping production descriptors."""

    def __init__(self, *, adapter: ConnectorAdapter) -> None:
        """Borrow a protocol-complete adapter configured with local Google endpoints."""
        self.adapter: ConnectorAdapter = adapter

    def resolve(
        self, *, connector_id: str, adapter_ref: str | None = None, config: Mapping[str, object] | None = None
    ) -> ConnectorAdapter:
        """Resolve the controlled Drive adapter; delegate other builtins unchanged."""
        if connector_id == "google_drive_docs":
            return self.adapter
        return super().resolve(connector_id=connector_id, adapter_ref=adapter_ref, config=config)


def build_service(*, repository: ConnectorMetadataRepository, adapter: ConnectorAdapter) -> ConnectorService:
    """Compose real foundation lifecycle and SQLite with a local vendor adapter."""
    locks = ConnectorLockManager(locks_dir=repository.connectors_dir / "locks")
    return ConnectorService(
        repository=repository,
        registry=LocalDriveRegistry(adapter=adapter),
        lock_manager=locks,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=locks),
    )
