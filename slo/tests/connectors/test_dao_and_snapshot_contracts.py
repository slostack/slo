"""Structural and SQLite behavior contracts for connector persistence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from src.connectors.dao import (
    ActionAuditEntryDAO,
    ActionConfirmationPreviewDAO,
    ActionPolicyDAO,
    ActionPolicyMode,
    ActiveConnectorSnapshotDAO,
    AdapterPreparedActionDAO,
    AuditOutcome,
    AuthorizationSnapshotDAO,
    AuthorizationSnapshotFactsDAO,
    ConfirmationPreviewFieldDAO,
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    OAuthProviderConfigDAO,
    PreparedActionDAO,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    SessionPromotionJournalDAO,
    WirePlanStepDAO,
    canonical_json_bytes,
    ensure_connector_config_free_of_secrets,
)
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorSecurityError,
    ConnectorStaleAuthorizationError,
)
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.schema import SCHEMA_V1, migrate

_NOW: datetime = datetime(2026, 11, 28, tzinfo=timezone.utc)


def _connection_dao(*, connection_id: str, credential_version: int = 1) -> ProviderConnectionDAO:
    """Build a valid persisted connection for repository contract tests."""
    return ProviderConnectionDAO(
        connection_id=connection_id,
        provider_key="test_provider",
        account_label="Test account",
        auth_method=ConnectorAuthMethod.OAUTH_PKCE,
        status=ConnectorStatus.CONNECTED,
        credential_version=credential_version,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _credential_dao(*, credential_version: int = 1) -> ProviderCredentialDAO:
    """Build a valid credential whose repr omits secret material."""
    return ProviderCredentialDAO(credential_version=credential_version, access_token="access-secret")


def _binding_dao(*, connection_id: str, connector_id: str = "test_connector") -> ConnectorBindingDAO:
    """Build a valid connector binding for an existing connection."""
    return ConnectorBindingDAO(
        connector_id=connector_id,
        connection_id=connection_id,
        transport_mode=ConnectorTransportMode.NATIVE,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def test_structural_validators_ddl_null_guards_snapshot_and_canonical_json(
    tmp_path: Path,
) -> None:
    """Validate connector DAOs, schema constraints, canonical bytes and real SQLite reads."""
    connection_id: str = str(uuid4())
    connection_dao: ProviderConnectionDAO = _connection_dao(connection_id=connection_id)
    credential_dao: ProviderCredentialDAO = _credential_dao()
    binding_dao: ConnectorBindingDAO = _binding_dao(connection_id=connection_id)

    with pytest.raises(ValidationError):
        ConnectorDescriptorDAO(
            connector_id="Bad ID",
            display_name="Bad",
            provider_key="test_provider",
            supported_auth_methods=(ConnectorAuthMethod.OAUTH_PKCE,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
        )
    with pytest.raises(ConnectorSecurityError, match="secret_in_connector_config"):
        ensure_connector_config_free_of_secrets(config={"nested": [{"CLIENT_SECRET": "secret-value"}]})
    with pytest.raises(ConnectorSecurityError, match="secret_in_connector_config"):
        ensure_connector_config_free_of_secrets(config={"endpoint": "https://user:secret@example.test/"})
    with pytest.raises(ConnectorSecurityError, match="secret_in_connector_config"):
        ensure_connector_config_free_of_secrets(
            config={"endpoint": "https://example.test/?access_token=secret-value"}
        )
    with pytest.raises(ValidationError):
        ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="test_provider",
            account_label="Test",
            auth_method=ConnectorAuthMethod.OAUTH_PKCE,
            status=ConnectorStatus.CONNECTED,
            expires_at=datetime(2026, 11, 28),
            created_at=_NOW,
            updated_at=_NOW,
        )
    with pytest.raises(ValidationError):
        ConnectorExecutionContextDAO(
            connection=connection_dao,
            binding=_binding_dao(connection_id=str(uuid4())),
            credential=credential_dao,
        )
    with pytest.raises(ValidationError):
        ConnectorExecutionContextDAO(
            connection=connection_dao,
            binding=binding_dao,
            credential=_credential_dao(credential_version=2),
        )
    with pytest.raises(ValidationError):
        ProviderCredentialDAO(access_token="short")
    with pytest.raises(ValidationError):
        ProviderCredentialDAO(extra_secrets={"too_short": "short"})
    with pytest.raises(ValidationError):
        ProviderCredentialDAO(extra_secrets={"too_large": "x" * 8200})
    with pytest.raises(ValidationError):
        AuthorizationSnapshotDAO(
            connector_id="test_connector",
            connection_id=connection_id,
            connection_security_version=1,
            binding_security_version=1,
            credential_version=1,
            account_subject=None,
            account_label="Test",
            status=ConnectorStatus.CONNECTED,
            auth_method=ConnectorAuthMethod.OAUTH_PKCE,
            granted_scopes=(),
            transport_mode=ConnectorTransportMode.NATIVE,
            enabled=True,
            resolved_policy=ActionPolicyMode.ALLOW,
            action_id="read",
            action_spec_sha256="z" * 64,
            authorization_fingerprint="a" * 64,
        )
    with pytest.raises(ValidationError):
        ConnectorActionResultDAO(
            connector_id="test_connector",
            action_id="read",
            summary="Accepted",
            write_outcome="succeeded",
            is_async_task=True,
        )
    with pytest.raises(ValidationError):
        SessionPromotionJournalDAO(
            connection_id=connection_id,
            provider_key="test_provider",
            target_credential_version=1,
            mode="fresh",
            staging_dir="../outside",
            rollback_dir=".rollback-12345678-1234-4234-8234-123456789abc",
            created_at=_NOW,
        )

    described_models: tuple[type[BaseModel], ...] = tuple(
        model
        for model in vars(__import__("src.connectors.dao", fromlist=["* "])).values()
        if isinstance(model, type) and issubclass(model, BaseModel) and model is not BaseModel
    )
    assert described_models
    for model in described_models:
        for field_name, model_field in model.model_fields.items():
            assert model_field.description, f"{model.__name__}.{field_name} has no description"

    assert canonical_json_bytes(value={"bool": True, "int": 1}) == b'{"bool":true,"int":1}'
    assert canonical_json_bytes(value={"é": ("雪", 1)}) == '{"é":["雪",1]}'.encode("utf-8")
    assert canonical_json_bytes(value=ConnectorTransportMode.NATIVE) == b'"native"'
    assert (
        canonical_json_bytes(
            value=WirePlanStepDAO(step_id="create", method="POST", target_template="/items", body_json="{}")
        )
        == b'{"allowed_response_bindings":[],"body_json":"{}","method":"POST","step_id":"create","target_template":"/items"}'
    )
    for invalid_number in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ConnectorConfigError, match="non_finite_json_value"):
            canonical_json_bytes(value=invalid_number)
    with pytest.raises(ConnectorConfigError):
        canonical_json_bytes(value={1: "not a string key"})
    with pytest.raises(ConnectorConfigError, match="unsupported_canonical_json_type"):
        canonical_json_bytes(value=object())

    preview_dao: ActionConfirmationPreviewDAO = ActionConfirmationPreviewDAO(
        headline="Confirm write",
        target_fields=(ConfirmationPreviewFieldDAO(label="Title", value="Example"),),
        total_chars=1,
        total_bytes=1,
    )
    assert canonical_json_bytes(value=preview_dao) == (
        b'{"content_sections":[],"headline":"Confirm write","is_oversized":false,'
        b'"oversized_cap_chars":65536,"target_fields":[{"label":"Title","value":"Example"}],'
        b'"total_bytes":1,"total_chars":1}'
    )
    prepared_payload: tuple[object, ...] = (
        "test_connector",
        "write_item",
        "{}",
        "{}",
        (),
        preview_dao,
    )
    prepared_action: PreparedActionDAO = PreparedActionDAO(
        connector_id="test_connector",
        action_id="write_item",
        canonical_arguments_json="{}",
        wire_plan_json="{}",
        authorization_fingerprint="a" * 64,
        confirmation_preview=preview_dao,
        audit_summary_redacted="Write item",
        payload_sha256=hashlib.sha256(canonical_json_bytes(value=prepared_payload)).hexdigest(),
    )
    prepared_action.verify_integrity()
    tampered_action: PreparedActionDAO = prepared_action.model_copy(update={"wire_plan_json": '{"x":1}'})
    with pytest.raises(ConnectorStaleAuthorizationError):
        tampered_action.verify_integrity()
    for action_class, arguments, prepared in (
        (ConnectorActionClass.MUTATING, {}, None),
        (ConnectorActionClass.READ, {}, prepared_action),
        (ConnectorActionClass.READ, None, None),
    ):
        with pytest.raises(ConnectorConfigError):
            PreparedActionDAO.validate_dispatch_contract(
                action_class=action_class, arguments=arguments, prepared_action=prepared
            )
    PreparedActionDAO.validate_dispatch_contract(
        action_class=ConnectorActionClass.MUTATING,
        arguments=None,
        prepared_action=prepared_action,
    )

    connectors_dir: Path = tmp_path / "connectors"
    missing_repository: ConnectorMetadataRepository = ConnectorMetadataRepository(
        connectors_dir=connectors_dir
    )
    assert missing_repository.read_active_snapshot_sync() == ActiveConnectorSnapshotDAO()
    assert not missing_repository.db_path.exists()

    repository: ConnectorMetadataRepository = missing_repository
    await repository.open()
    try:
        database_connection: sqlite3.Connection = sqlite3.connect(repository.db_path)
        try:
            database_connection.execute("PRAGMA foreign_keys=ON")
            with pytest.raises(sqlite3.IntegrityError):
                database_connection.execute(
                    "INSERT INTO provider_connections (connection_id, provider_key, account_label, auth_method, "
                    "status, created_at, updated_at) VALUES (NULL, 'nullpk', 'Account', 'oauth_pkce', "
                    "'connected', '2026-11-28T00:00:00+00:00', '2026-11-28T00:00:00+00:00')"
                )
            with pytest.raises(sqlite3.IntegrityError):
                database_connection.execute(
                    "INSERT INTO provider_credentials (connection_id, credential_version, updated_at) "
                    "VALUES (NULL, 1, 'now')"
                )
            with pytest.raises(sqlite3.IntegrityError):
                database_connection.execute(
                    "INSERT INTO provider_credentials (connection_id, credential_version, updated_at) "
                    "VALUES ('00000000-0000-4000-8000-000000000001', 1, 'now')"
                )
            with pytest.raises(sqlite3.IntegrityError):
                database_connection.execute(
                    "INSERT INTO connector_bindings (connector_id, connection_id, transport_mode, created_at, "
                    "updated_at) VALUES ('test_connector', NULL, 'native', 'now', 'now')"
                )
        finally:
            database_connection.close()
        action_spec: ConnectorActionSpecDAO = ConnectorActionSpecDAO(
            action_id="read_item",
            description="Read one item",
            action_class=ConnectorActionClass.READ,
        )
        stored_binding: ConnectorBindingDAO = binding_dao.model_copy(
            update={"cached_actions": (action_spec,)}
        )
        await repository.commit_connection_atomic(
            connection=connection_dao,
            credential=credential_dao,
            binding=stored_binding,
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        snapshot_writer: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(Path(__file__).with_name("_lock_holder_process.py")),
            "--mode",
            "snapshot-writer",
            "--connectors-dir",
            str(connectors_dir),
            "--connection-id",
            connection_id,
            cwd=str(Path(__file__).resolve().parents[2]),
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        snapshot_reader = asyncio.create_task(
            repository.find_authorization_snapshot(connector_id="test_connector", action_id="read_item")
        )
        try:
            writer_message: bytes = await asyncio.wait_for(snapshot_writer.stdout.readline(), timeout=10.0)  # type: ignore[union-attr]
            assert writer_message == b"ready\n"
            first_snapshot_optional: Optional[AuthorizationSnapshotFactsDAO] = await asyncio.wait_for(
                snapshot_reader, timeout=10.0
            )
            assert first_snapshot_optional is not None
            first_snapshot: AuthorizationSnapshotFactsDAO = first_snapshot_optional
            assert first_snapshot.connection.account_label == "Test account"
            assert first_snapshot.binding.config == {}
            snapshot_writer.stdin.write(b"commit\n")  # type: ignore[union-attr]
            await snapshot_writer.stdin.drain()  # type: ignore[union-attr]
            assert await asyncio.wait_for(snapshot_writer.wait(), timeout=10.0) == 0
            second_snapshot_optional: Optional[AuthorizationSnapshotFactsDAO] = (
                await repository.find_authorization_snapshot(
                    connector_id="test_connector", action_id="read_item"
                )
            )
            assert second_snapshot_optional is not None
            second_snapshot: AuthorizationSnapshotFactsDAO = second_snapshot_optional
            assert second_snapshot.connection.account_label == "New label"
            assert second_snapshot.binding.config == {"generation": "new"}
        finally:
            if snapshot_writer.returncode is None:
                snapshot_writer.kill()
                await snapshot_writer.wait()
        assert repository.read_active_snapshot_sync().bindings
        assert not repository.find_adapter_ref_sync(connector_id="test_connector")
        assert (connectors_dir / "connectors.db-shm").exists() or (
            connectors_dir / "connectors.db-wal"
        ).exists()
    finally:
        await repository.close()

    assert SCHEMA_V1
    schema_connection: sqlite3.Connection = sqlite3.connect(":memory:")
    try:
        migrate(connection=schema_connection)
        assert schema_connection.execute("PRAGMA user_version").fetchone() == (1,)
    finally:
        schema_connection.close()
