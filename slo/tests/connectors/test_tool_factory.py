"""Connector tool assembly over cached SQLite snapshots and strict invocation boundaries."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.connectors.auth.refresher import ConnectorTokenRefresher
from collections.abc import Mapping
from typing import Optional, cast

from langchain_core.tools import BaseTool
from pydantic import BaseModel

from src.agents.slo_agent.tool_execution.dao import (
    ToolCallEnvelopeDAO,
    ToolConcurrencyClass,
    ToolExecutionPlanDAO,
)
from src.agents.slo_agent.tool_execution.executors import SequentialToolExecutor
from src.connectors.dao import (
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    AuthResultDAO,
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    PreparedActionDAO,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
)
from src.connectors.errors import ConnectorConfigError
from src.connectors.locks import ConnectorLockManager
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.protocol import AuthCallbacksProtocol, ConnectorAdapter
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory


class CustomReadConnector:
    """Provide one importable inert custom adapter for a real registry journey."""

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Describe the custom read connector persisted by the test journey."""
        return ConnectorDescriptorDAO(
            connector_id="custom_read",
            display_name="Custom read",
            provider_key="custom_provider",
            supported_auth_methods=(ConnectorAuthMethod.API_TOKEN,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Declare one strict custom read action."""
        return (_read_action(),)

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Reject connection setup because this journey begins from committed state."""
        raise NotImplementedError

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Reject token refresh because an API token has no refresh workflow."""
        raise AssertionError("Custom API-token reads must not refresh")

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Keep remote revocation outside this read-only journey."""
        return None

    async def prepare_action(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Mapping[str, object],
    ) -> AdapterPreparedActionDAO:
        """Reject preparation because READ+ALLOW must dispatch raw arguments."""
        raise AssertionError("Custom READ+ALLOW must not prepare")

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Return one observed value from raw READ+ALLOW arguments."""
        assert arguments is not None and prepared_action is None
        return ConnectorActionResultDAO(
            connector_id="custom_read",
            action_id=action_id,
            summary="Read custom value.",
            data={"value": arguments["key"]},
        )

    async def close(self) -> None:
        """Retire no resources because the custom adapter owns no clients."""
        return None


def _read_action() -> ConnectorActionSpecDAO:
    """Build the bounded read declaration used by real SQLite tool snapshots."""
    return ConnectorActionSpecDAO(
        action_id="read_value",
        description="Read one connector value.",
        action_class=ConnectorActionClass.READ,
        input_json_schema={
            "type": "object",
            "properties": {"key": {"type": "string", "minLength": 1}},
            "required": ["key"],
            "additionalProperties": False,
        },
    )


async def _seed_active_binding(
    *, connectors_dir: Path, connector_id: str, provider_key: str
) -> ConnectorService:
    """Persist one active binding and return its normal SQLite-backed service."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=ConnectorRegistry(),
        lock_manager=lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
    )
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    await repository.open()
    await repository.commit_connection_atomic(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key=provider_key,
            account_label="Synthetic test account",
            auth_method=ConnectorAuthMethod.OAUTH_PKCE,
            status=ConnectorStatus.CONNECTED,
            created_at=now,
            updated_at=now,
        ),
        credential=ProviderCredentialDAO(access_token="synthetic-access-token"),
        binding=ConnectorBindingDAO(
            connector_id=connector_id,
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            cached_actions=(_read_action(),),
            created_at=now,
            updated_at=now,
        ),
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    return service


async def test_active_tools_enforce_schema_and_executor_correlation_from_real_sqlite(
    tmp_path: Path,
) -> None:
    """Expose cached read tools, reject malformed args and require executor call identity."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = await _seed_active_binding(
        connectors_dir=connectors_dir,
        connector_id="gmail",
        provider_key="google",
    )
    try:
        connector_tools = ConnectorToolFactory.build_active_tools(
            service=service,
            gate_holder=ConfirmationGateHolder(),
            existing_tool_names=frozenset({"read"}),
        )
        assert [connector_tool.name for connector_tool in connector_tools] == ["gmail_read_value"]
        connector_tool = connector_tools[0]
        assert connector_tool.args_schema is not None
        argument_schema: type[BaseModel] = cast(type[BaseModel], connector_tool.args_schema)
        with pytest.raises(ValidationError):
            argument_schema.model_validate({"key": "", "extra": True})
        with pytest.raises(ConnectorConfigError, match="missing_tool_call_id"):
            await connector_tool.ainvoke({"key": "present"}, config={})
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            audit_count: int = database.execute("SELECT COUNT(*) FROM action_audit_log").fetchone()[0]
        assert audit_count == 0
        with pytest.raises(ConnectorConfigError, match="duplicate_tool_name"):
            ConnectorToolFactory.build_active_tools(
                service=service,
                gate_holder=ConfirmationGateHolder(),
                existing_tool_names=frozenset({"gmail_read_value"}),
            )
    finally:
        await service.close()


async def test_read_active_tool_names_uses_existing_read_only_snapshot(tmp_path: Path) -> None:
    """Inspect cached tool names without creating persistence or reading credential rows."""
    absent_connectors_dir: Path = tmp_path / "absent"
    absent_service: ConnectorService = ConnectorService.build(connectors_dir=absent_connectors_dir)
    try:
        assert (
            ConnectorToolFactory.read_active_tool_names_sync(connectors_dir=absent_connectors_dir)
            == frozenset()
        )
        assert not (absent_connectors_dir / "connectors.db").exists()
    finally:
        await absent_service.close()

    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = await _seed_active_binding(
        connectors_dir=connectors_dir,
        connector_id="gmail",
        provider_key="google",
    )
    database_path: Path = connectors_dir / "connectors.db"
    before_bytes: bytes = database_path.read_bytes()
    try:
        assert ConnectorToolFactory.read_active_tool_names_sync(connectors_dir=connectors_dir) == frozenset(
            {"gmail_read_value"}
        )
        assert database_path.read_bytes() == before_bytes
        with sqlite3.connect(database_path) as database:
            credential_count: int = database.execute("SELECT COUNT(*) FROM provider_credentials").fetchone()[
                0
            ]
        assert credential_count == 1
    finally:
        await service.close()


@pytest.mark.parametrize(
    ("connector_id", "provider_key", "action_id", "expected_tool_name"),
    [
        ("gmail", "google", "gmail_send_message", "gmail_send_message"),
        (
            "google_drive_docs",
            "google",
            "google_drive_search_files",
            "google_drive_search_files",
        ),
        (
            "google_drive_docs",
            "google",
            "google_docs_read_document",
            "google_docs_read_document",
        ),
        ("custom_read", "custom_provider", "read_value", "custom_read_read_value"),
    ],
)
async def test_active_tool_names_preserve_builtin_canonical_actions_and_prefix_custom_actions(
    *,
    tmp_path: Path,
    connector_id: str,
    provider_key: str,
    action_id: str,
    expected_tool_name: str,
) -> None:
    """Keep provider action names canonical while namespacing unprefixed custom actions."""
    connectors_dir: Path = tmp_path / connector_id
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=ConnectorRegistry(),
        lock_manager=lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
    )
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    action_spec: ConnectorActionSpecDAO = ConnectorActionSpecDAO(
        action_id=action_id,
        description="Read or write one connector value.",
        action_class=ConnectorActionClass.READ,
        input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    await repository.open()
    await repository.commit_connection_atomic(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key=provider_key,
            account_label="Tool name test",
            auth_method=ConnectorAuthMethod.API_TOKEN,
            status=ConnectorStatus.CONNECTED,
            created_at=now,
            updated_at=now,
        ),
        credential=ProviderCredentialDAO(access_token="tool-name-secret-token"),
        binding=ConnectorBindingDAO(
            connector_id=connector_id,
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            adapter_ref=(
                "tests.connectors.test_tool_factory:CustomReadConnector"
                if connector_id == "custom_read"
                else None
            ),
            cached_actions=(action_spec,),
            created_at=now,
            updated_at=now,
        ),
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    try:
        active_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
            service=service,
            gate_holder=ConfirmationGateHolder(),
        )
        assert [tool.name for tool in active_tools] == [expected_tool_name]
        assert ConnectorToolFactory.read_active_tool_names_sync(connectors_dir=connectors_dir) == frozenset(
            {expected_tool_name}
        )
    finally:
        await service.close()


async def test_blocked_binding_is_suppressed_without_tool_exposure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hide cached tools for a disabled experimental connector without policy side effects."""
    connectors_dir: Path = tmp_path / "connectors"
    service: ConnectorService = await _seed_active_binding(
        connectors_dir=connectors_dir,
        connector_id="whatsapp_experimental",
        provider_key="whatsapp_experimental",
    )
    monkeypatch.delenv("SLO_CONNECTOR_WHATSAPP_EXPERIMENTAL", raising=False)
    try:
        connector_tools = ConnectorToolFactory.build_active_tools(
            service=service,
            gate_holder=ConfirmationGateHolder(),
            existing_tool_names=frozenset(),
        )
        assert connector_tools == []
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            audit_count: int = database.execute("SELECT COUNT(*) FROM action_audit_log").fetchone()[0]
        assert audit_count == 0
    finally:
        await service.close()


_DOCS_EDIT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "const": "apply"},
        "count": {"type": "integer", "exclusiveMinimum": 0},
        "label": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "note": {"type": "string"},
        "operation": {
            "oneOf": [{"$ref": "#/$defs/insert"}, {"$ref": "#/$defs/delete"}],
            "discriminator": {"propertyName": "kind"},
        },
    },
    "required": ["mode", "count", "label", "operation"],
    "additionalProperties": False,
    "$defs": {
        "insert": {
            "type": "object",
            "properties": {"kind": {"type": "string", "const": "insert"}, "text": {"type": "string"}},
            "required": ["kind", "text"],
            "additionalProperties": False,
        },
        "delete": {
            "type": "object",
            "properties": {"kind": {"type": "string", "const": "delete"}, "length": {"type": "integer"}},
            "required": ["kind", "length"],
            "additionalProperties": False,
        },
    },
}


@pytest.mark.parametrize(
    "unsupported_schema",
    [
        {"type": "object", "properties": {}, "allOf": [{"type": "object"}]},
        {"type": "object", "properties": {"a": {"$ref": "https://example.test/schema.json"}}},
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/loop"}},
            "$defs": {"loop": {"$ref": "#/$defs/loop"}},
        },
        {"type": "object", "properties": {}, "additionalProperties": True},
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/x", "description": "sibling"}},
            "$defs": {"x": {"type": "string"}},
        },
        {
            "type": "object",
            "properties": {
                "a": {
                    "type": "array",
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "array",
                                "items": {
                                    "type": "array",
                                    "items": {
                                        "type": "array",
                                        "items": {
                                            "type": "array",
                                            "items": {
                                                "type": "array",
                                                "items": {"type": "array", "items": {"type": "string"}},
                                            },
                                        },
                                    },
                                },
                            },
                        },
                    },
                }
            },
        },
    ],
)
def test_unsupported_json_schema_constructs_fail_closed(unsupported_schema: dict[str, object]) -> None:
    """Reject lossy or unsafe schema constructs with the single shared fail-closed policy."""
    with pytest.raises(ConnectorConfigError, match="unsupported_input_schema"):
        ConnectorToolFactory.ensure_supported_schema(schema=unsupported_schema)


async def test_bounded_schema_oneof_discriminator_collisions_and_legacy_coexistence(tmp_path: Path) -> None:
    """Bind const, discriminated $ref unions, exclusiveMinimum and required-nullable fields exactly."""
    connectors_dir: Path = tmp_path / "connectors"
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=ConnectorRegistry(),
        lock_manager=lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
    )
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    await repository.open()
    await repository.commit_connection_atomic(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="custom_provider",
            account_label="Schema account",
            auth_method=ConnectorAuthMethod.API_TOKEN,
            status=ConnectorStatus.CONNECTED,
            created_at=now,
            updated_at=now,
        ),
        credential=ProviderCredentialDAO(access_token="schema-secret-token"),
        binding=ConnectorBindingDAO(
            connector_id="custom_read",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            adapter_ref="tests.connectors.test_tool_factory:CustomReadConnector",
            cached_actions=(
                ConnectorActionSpecDAO(
                    action_id="edit_document",
                    description="Apply one tagged document edit.",
                    action_class=ConnectorActionClass.MUTATING,
                    input_json_schema=_DOCS_EDIT_SCHEMA,
                ),
            ),
            created_at=now,
            updated_at=now,
        ),
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    try:
        tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
            service=service, gate_holder=ConfirmationGateHolder()
        )
        edit_schema: type[BaseModel] = cast(type[BaseModel], tools[0].args_schema)
        valid_insert: dict[str, object] = {
            "mode": "apply",
            "count": 1,
            "label": None,
            "operation": {"kind": "insert", "text": "hello"},
        }
        edit_schema.model_validate(valid_insert)
        edit_schema.model_validate({**valid_insert, "operation": {"kind": "delete", "length": 3}})
        edit_schema.model_validate({**valid_insert, "note": "optional field present"})
        invalid_arguments: list[dict[str, object]] = [
            {**valid_insert, "mode": "preview"},
            {**valid_insert, "count": 0},
            {**valid_insert, "count": True},
            {key: value for key, value in valid_insert.items() if key != "label"},
            {**valid_insert, "operation": {"kind": "insert", "length": 3}},
            {**valid_insert, "operation": {"kind": "rename", "text": "x"}},
            {**valid_insert, "count": float("nan")},
        ]
        for invalid_argument in invalid_arguments:
            with pytest.raises(ValidationError):
                edit_schema.model_validate(invalid_argument)
        assert ConnectorToolFactory.is_read_only_tool(tool=tools[0]) is False
    finally:
        await service.close()
