"""Exercise connector tools from the real tool executor through SQLite and adapter dispatch."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import sqlite3
from typing import Mapping, Optional, cast
from unittest.mock import patch
from uuid import uuid4

from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from pydantic import BaseModel
from typer.testing import CliRunner
from pydantic import ValidationError
import pytest

from src.agents.base import LLMBuildResult
from src.agents.providers import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_resolver import CredentialResolver

from src.connectors.dao import (
    ActionPolicyMode,
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    ActionConfirmationPreviewDAO,
    ConfirmationPreviewContentSectionDAO,
    ConfirmationPreviewFieldDAO,
    canonical_json_bytes,
    AuthResultDAO,
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    AuditOutcome,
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
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConfirmationGateHolder,
)
from src.connectors.adapters.gmail.client import GmailUncertainWriteError
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorReauthRequiredAfterPartialWriteError,
    ConnectorReauthRequiredError,
    ConnectorDisabledError,
    ConnectorNotConnectedError,
    ConnectorTransportError,
    ConnectorUncertainWriteError,
)
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.redactor import SecretRedactor
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import AuthCallbacksProtocol, ConnectorAdapter
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from src.cli.app import app as cli_app
from src.agents.slo_agent.tool_execution.dao import (
    ToolCallEnvelopeDAO,
    ToolConcurrencyClass,
    ToolExecutionPlanDAO,
    ToolResultDAO,
)
from src.agents.slo_agent.tool_execution.executors import SequentialToolExecutor


class RecordingReadConnector:
    """Return one read result and record whether the service prepared or mutated inputs."""

    def __init__(self) -> None:
        """Start with empty observations of adapter calls."""
        self.prepare_calls: int = 0
        self.refresh_calls: int = 0
        self.prepare_action_ids: list[str] = []
        self.execute_calls: list[tuple[str, Optional[dict[str, object]], Optional[PreparedActionDAO]]] = []

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Describe the synthetic registered connector."""
        return ConnectorDescriptorDAO(
            connector_id="journey_connector",
            display_name="Journey Connector",
            provider_key="journey_provider",
            supported_auth_methods=(ConnectorAuthMethod.API_TOKEN, ConnectorAuthMethod.OAUTH_PKCE),
            default_transport_mode=ConnectorTransportMode.NATIVE,
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Declare one strict read action for factory binding."""
        input_json_schema: dict[str, object] = {
            "type": "object",
            "properties": {
                "key": {"type": "string", "minLength": 3, "maxLength": 30},
                "count": {"type": "integer", "exclusiveMinimum": 0},
                "optional_label": {"type": "string", "maxLength": 20},
            },
            "required": ["key", "count"],
            "additionalProperties": False,
        }
        return (
            ConnectorActionSpecDAO(
                action_id="read_value",
                description="Read the stored journey value.",
                action_class=ConnectorActionClass.READ,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="read_other_value",
                description="Read another stored journey value.",
                action_class=ConnectorActionClass.READ,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="write_value",
                description="Write a journey value.",
                action_class=ConnectorActionClass.MUTATING,
                requires_preparation_read=True,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="read_confirm_value",
                description="Read a value after interactive confirmation.",
                action_class=ConnectorActionClass.READ,
                required_scopes=("journey.scope",),
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="read_union_value",
                description="Read a value matching exactly one declared type.",
                action_class=ConnectorActionClass.READ,
                input_json_schema={
                    "type": "object",
                    "properties": {
                        "value": {
                            "oneOf": [
                                {"type": "integer", "minimum": 0},
                                {"type": "number", "maximum": 10},
                            ]
                        }
                    },
                    "required": ["value"],
                    "additionalProperties": False,
                },
            ),
            ConnectorActionSpecDAO(
                action_id="read_missing_scope",
                description="Read a scope-protected value.",
                action_class=ConnectorActionClass.READ,
                required_scopes=("missing.scope",),
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="read_denied_value",
                description="Read a locally denied value.",
                action_class=ConnectorActionClass.READ,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="read_error_value",
                description="Read one typed error-boundary value.",
                action_class=ConnectorActionClass.READ,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="read_runtime_error",
                description="Read one value with an unexpected adapter failure.",
                action_class=ConnectorActionClass.READ,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="write_partial_value",
                description="Write one partially completed value.",
                action_class=ConnectorActionClass.MUTATING,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="write_cancelled_value",
                description="Write one value and then observe cancellation.",
                action_class=ConnectorActionClass.MUTATING,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="write_uncertain_value",
                description="Write one value with an uncertain result.",
                action_class=ConnectorActionClass.MUTATING,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="write_prepare_cancelled_value",
                description="Write one value cancelled while preparing.",
                action_class=ConnectorActionClass.MUTATING,
                input_json_schema=input_json_schema,
            ),
            ConnectorActionSpecDAO(
                action_id="write_prepare_error_value",
                description="Write one value whose preparation fails safely.",
                action_class=ConnectorActionClass.MUTATING,
                input_json_schema=input_json_schema,
            ),
        )

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Reject auth because the journey starts from a seeded SQLite connection."""
        raise NotImplementedError

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Record a refresh needed only by a confirmation preview that reads provider state."""
        self.refresh_calls += 1
        return RefreshResultDAO(credential=context.credential)

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Retain the inert adapter protocol without external revocation."""
        return None

    async def prepare_action(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Mapping[str, object],
    ) -> AdapterPreparedActionDAO:
        """Build a local immutable preview after recording the requested action."""
        self.prepare_calls += 1
        self.prepare_action_ids.append(action_id)
        if action_id == "write_prepare_cancelled_value":
            raise asyncio.CancelledError
        if action_id == "write_prepare_error_value":
            raise ConnectorTransportError("journey-secret-token")
        canonical_arguments_json: str = canonical_json_bytes(value=dict(arguments)).decode("utf-8")
        target_value: str = str(arguments["key"])
        preview_field: ConfirmationPreviewFieldDAO = ConfirmationPreviewFieldDAO(
            label="Key", value=target_value
        )
        preview_content: str = json.dumps(dict(arguments), sort_keys=True, separators=(",", ":"))
        preview_section: ConfirmationPreviewContentSectionDAO = ConfirmationPreviewContentSectionDAO(
            title="Requested value",
            content=preview_content,
            char_count=len(preview_content),
            byte_count=len(preview_content.encode("utf-8")),
            content_sha256=hashlib.sha256(preview_content.encode("utf-8")).hexdigest(),
        )
        preview_parts: tuple[str, ...] = (
            f"Key: {target_value}",
            f"Requested value: {preview_content}",
        )
        preview: ActionConfirmationPreviewDAO = ActionConfirmationPreviewDAO(
            headline=f"Confirm {action_id}",
            target_fields=(preview_field,),
            content_sections=(preview_section,),
            total_chars=sum(len(part) for part in preview_parts),
            total_bytes=sum(len(part.encode("utf-8")) for part in preview_parts),
        )
        return AdapterPreparedActionDAO(
            connector_id="journey_connector",
            action_id=action_id,
            canonical_arguments_json=canonical_arguments_json,
            wire_plan_json="{}",
            confirmation_preview=preview,
            audit_summary_redacted=f"{action_id} prepared",
        )

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Return one visible result and retain the exact dispatch contract."""
        if action_id == "write_value":
            raise AssertionError("Headless confirmation must block mutation dispatch")
        if action_id == "read_confirm_value":
            if prepared_action is None or arguments is not None:
                raise AssertionError("READ+CONFIRM must dispatch the prepared action")
            self.execute_calls.append((action_id, None, prepared_action))
            return ConnectorActionResultDAO(
                connector_id="journey_connector",
                action_id=action_id,
                summary="Confirmed read.",
                data={"approved": True},
            )
        if action_id == "read_missing_scope":
            raise AssertionError("Scope denial must block provider dispatch")
        if action_id == "read_denied_value":
            raise AssertionError("Policy denial must block provider dispatch")
        if action_id == "read_error_value":
            raise ConnectorTransportError("journey-secret-token")
        if action_id == "read_runtime_error":
            raise RuntimeError("unexpected failure included journey-secret-token")
        if action_id == "write_uncertain_value":
            error: GmailUncertainWriteError = GmailUncertainWriteError(
                error_code="write_outcome_uncertain",
                client_message_id="<uncertain@example.test>",
            )
            error.reconciliation_ids["provider_id"] = "journey-secret-token"
            error.reconciliation_ids["draft_id"] = "draft-uncertain"
            return await self._raise_uncertain_write(error=error)
        if action_id == "write_cancelled_value":
            if prepared_action is None or arguments is not None:
                raise AssertionError("Allowed mutations must dispatch only their prepared plan")
            self.execute_calls.append((action_id, None, prepared_action))
            cancellation_error: asyncio.CancelledError = asyncio.CancelledError()
            setattr(cancellation_error, "reconciliation_ids", {"draft_id": "draft-cancelled"})
            raise cancellation_error
        if action_id == "write_partial_value":
            if prepared_action is None or arguments is not None:
                raise AssertionError("Allowed mutations must dispatch only their prepared plan")
            self.execute_calls.append((action_id, None, prepared_action))
            return ConnectorActionResultDAO(
                connector_id="journey_connector",
                action_id=action_id,
                summary="Provider accepted part of the write.",
                write_outcome="partial",
                reconciliation_ids={"draft_id": "draft-partial"},
            )
        action_arguments: Optional[dict[str, object]] = dict(arguments) if arguments is not None else None
        self.execute_calls.append((action_id, action_arguments, prepared_action))
        return ConnectorActionResultDAO(
            connector_id="journey_connector",
            action_id=action_id,
            summary="Value read.",
            data={
                "value": action_arguments["key"] if action_arguments is not None else "missing",
                "token_echo": "journey-secret-token",
            },
        )

    async def _raise_uncertain_write(self, *, error: GmailUncertainWriteError) -> ConnectorActionResultDAO:
        """Preserve a possible provider effect as a typed exception with recovery metadata."""
        raise error

    async def close(self) -> None:
        """Release no resources because this adapter owns no clients."""
        return None


class RecordingApprovalGate:
    """Approve one connector preview while retaining its exact request identity."""

    is_interactive: bool = True

    def __init__(
        self,
        *,
        mismatch_confirmation_id: bool = False,
        mutate_policy_during_approval: bool = False,
        connector_service: ConnectorService | None = None,
    ) -> None:
        """Record previews and optionally change committed policy before approval returns."""
        self._mismatch_confirmation_id: bool = mismatch_confirmation_id
        self._mutate_policy_during_approval: bool = mutate_policy_during_approval
        self._connector_service: ConnectorService | None = connector_service
        self.requests: list[ActionConfirmationRequestDAO] = []

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Approve only the recorded request, or inject a stale identifier for rejection coverage."""
        self.requests.append(request)
        if self._mutate_policy_during_approval:
            assert self._connector_service is not None
            await self._connector_service.set_policy(
                connector_id=request.connector_id,
                action_id=request.action_id,
                mode=ActionPolicyMode.DENY,
            )
        confirmation_id: str = str(uuid4()) if self._mismatch_confirmation_id else request.confirmation_id
        return ApprovalResultDAO(
            confirmation_id=confirmation_id,
            tool_call_id=request.tool_call_id,
            payload_sha256=request.payload_sha256,
            authorization_fingerprint=request.authorization_fingerprint,
            approved=True,
            decision_reason="user_approved",
        )

    async def cancel_all(self, *, reason: str) -> None:
        """Retain the narrow confirmation-gate lifecycle interface."""
        return None

    async def close(self) -> None:
        """Retain the narrow confirmation-gate lifecycle interface."""
        return None


class RecordingReadRegistry(ConnectorRegistry):
    """Resolve one adapter while preserving its descriptor as a registry builtin."""

    def __init__(self, *, adapter: RecordingReadConnector) -> None:
        """Retain the adapter instance observed by this test."""
        self._adapter: RecordingReadConnector = adapter

    def get_builtin_descriptor(self, *, connector_id: str) -> ConnectorDescriptorDAO:
        """Return the fake descriptor for its sole connector."""
        if connector_id == "journey_connector":
            return self._adapter.descriptor()
        return super().get_builtin_descriptor(connector_id=connector_id)

    def resolve(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str] = None,
        config: Optional[Mapping[str, object]] = None,
    ) -> ConnectorAdapter:
        """Return the injected fake adapter for this one descriptor."""
        if connector_id == "journey_connector":
            return self._adapter
        return super().resolve(connector_id=connector_id, adapter_ref=adapter_ref, config=config)

    def builtin_names(self) -> tuple[str, ...]:
        """Include the synthetic descriptor in stable built-in ordering."""
        return tuple(sorted((*super().builtin_names(), "journey_connector")))


def test_connector_policy_cli_round_trips_through_real_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manage connector policies through Typer and read back the persisted SQLite row."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))

    async def seed_policy_binding() -> ConnectorService:
        """Commit one active Gmail-shaped binding into disposable SQLite."""
        repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
        lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
        connector_service: ConnectorService = ConnectorService(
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
                provider_key="google",
                account_label="CLI policy test account",
                auth_method=ConnectorAuthMethod.API_TOKEN,
                status=ConnectorStatus.CONNECTED,
                created_at=now,
                updated_at=now,
            ),
            credential=ProviderCredentialDAO(access_token="policy-test-secret-token"),
            binding=ConnectorBindingDAO(
                connector_id="gmail",
                connection_id=connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=(
                    ConnectorActionSpecDAO(
                        action_id="read_value",
                        description="Read one test value.",
                        action_class=ConnectorActionClass.READ,
                        input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
                    ),
                ),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        return connector_service

    seeded_service: ConnectorService = asyncio.run(seed_policy_binding())
    runner: CliRunner = CliRunner()
    try:
        empty_result = runner.invoke(app=cli_app, args=["connector", "policy", "list"])
        assert empty_result.exit_code == 0, empty_result.output
        assert "No connector action policies configured." in empty_result.stdout

        set_result = runner.invoke(
            app=cli_app,
            args=["connector", "policy", "set", "gmail", "read_value", "deny"],
        )
        assert set_result.exit_code == 0, set_result.output
        assert (
            "gmail" in set_result.stdout and "read_value" in set_result.stdout and "deny" in set_result.stdout
        )

        list_result = runner.invoke(
            app=cli_app,
            args=["connector", "policy", "list", "gmail"],
        )
        assert list_result.exit_code == 0, list_result.output
        assert "connector_id" in list_result.stdout and "updated_at" in list_result.stdout
        with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
            stored_policies: list[tuple[str, str, str]] = database_connection.execute(
                "SELECT connector_id, action_id, mode FROM action_policies ORDER BY connector_id, action_id"
            ).fetchall()
        assert stored_policies == [("gmail", "read_value", "deny")]

        invalid_action_result = runner.invoke(
            app=cli_app,
            args=["connector", "policy", "set", "gmail", "not-valid", "deny"],
        )
        assert invalid_action_result.exit_code == 2
        unavailable_result = runner.invoke(
            app=cli_app,
            args=["connector", "policy", "set", "missing_connector", "read_value", "allow"],
        )
        assert unavailable_result.exit_code == 3
    finally:
        asyncio.run(seeded_service.close())


async def test_malformed_cached_metadata_is_audited_before_tool_execution(tmp_path: Path) -> None:
    """Audit malformed committed action declarations without preparing or dispatching them."""
    adapter: RecordingReadConnector = RecordingReadConnector()
    connectors_dir: Path = tmp_path / "connectors"
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    refresher: ConnectorTokenRefresher = ConnectorTokenRefresher(
        repository=repository, lock_manager=lock_manager
    )
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=RecordingReadRegistry(adapter=adapter),
        lock_manager=lock_manager,
        refresher=refresher,
    )
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    try:
        await repository.open()
        await repository.commit_connection_atomic(
            connection=ProviderConnectionDAO(
                connection_id=connection_id,
                provider_key="journey_provider",
                account_label="Journey account",
                auth_method=ConnectorAuthMethod.OAUTH_PKCE,
                status=ConnectorStatus.CONNECTED,
                granted_scopes=("journey.scope",),
                created_at=now,
                updated_at=now,
            ),
            credential=ProviderCredentialDAO(access_token="journey-secret-token"),
            binding=ConnectorBindingDAO(
                connector_id="journey_connector",
                connection_id=connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=adapter.actions(),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        connector_tool: BaseTool = ConnectorToolFactory.build_active_tools(
            service=service,
            gate_holder=ConfirmationGateHolder(),
            existing_tool_names=frozenset(),
        )[0]
        with sqlite3.connect(repository.db_path) as database_connection:
            database_connection.execute(
                "UPDATE connector_bindings SET cached_actions_json = ? WHERE connector_id = ?",
                ("{malformed", "journey_connector"),
            )
            stored_actions_json: str = database_connection.execute(
                "SELECT cached_actions_json FROM connector_bindings WHERE connector_id = ?",
                ("journey_connector",),
            ).fetchone()[0]
        assert stored_actions_json == "{malformed"

        tool_message: ToolMessage = await _invoke_tool_call(
            tool=connector_tool,
            tool_call_id="call-malformed-cached-metadata",
            arguments={"key": "must-not-dispatch", "count": 14},
        )

        assert tool_message.status == "error"
        assert str(tool_message.content) == _connector_error_content(
            error_type="ConnectorConfigError", error_code="corrupt_cached_metadata"
        )
        assert adapter.prepare_calls == 0
        assert adapter.refresh_calls == 0
        assert adapter.execute_calls == []
        with sqlite3.connect(repository.db_path) as database_connection:
            audit_rows: list[tuple[str, str, str]] = database_connection.execute(
                "SELECT action_id, decision, outcome FROM action_audit_log " "WHERE connector_id = ?",
                ("journey_connector",),
            ).fetchall()
        assert audit_rows == [("read_value", "blocked_unavailable", AuditOutcome.BLOCKED.value)]
    finally:
        await service.close()


async def test_stage_a_blocked_connector_does_not_create_sqlite(tmp_path: Path) -> None:
    """Reject a disabled built-in before persistence, credentials, or adapter activity exists."""
    connectors_dir: Path = tmp_path / "blocked-connectors"
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        with pytest.raises(ConnectorDisabledError):
            await service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="whatsapp_experimental",
                    action_id="read_value",
                    tool_call_id="blocked-call",
                    arguments={},
                )
            )
        assert not (connectors_dir / "connectors.db").exists()
    finally:
        await service.close()

    existing_repository: ConnectorMetadataRepository = ConnectorMetadataRepository(
        connectors_dir=connectors_dir
    )
    await existing_repository.open()
    await existing_repository.close()
    existing_db_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        with pytest.raises(ConnectorDisabledError):
            await existing_db_service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="whatsapp_experimental",
                    action_id="read_value",
                    tool_call_id="blocked-call-existing-db",
                    arguments={},
                )
            )
    finally:
        await existing_db_service.close()
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        blocked_audit_rows: list[tuple[str, Optional[str], str, str, str]] = database.execute(
            "SELECT connector_id, connection_id, action_class, decision, outcome FROM action_audit_log"
        ).fetchall()
    assert blocked_audit_rows == [
        ("whatsapp_experimental", None, "mutating", "blocked_unavailable", "blocked")
    ]


async def test_standalone_agent_builds_connector_tools_from_isolated_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind cached connectors through the standalone agent's owned service lifecycle."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    action_spec: ConnectorActionSpecDAO = ConnectorActionSpecDAO(
        action_id="read_value",
        description="Read one standalone connector value.",
        action_class=ConnectorActionClass.READ,
        input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    await repository.open()
    await repository.commit_connection_atomic(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="google",
            account_label="Standalone test account",
            auth_method=ConnectorAuthMethod.API_TOKEN,
            status=ConnectorStatus.CONNECTED,
            created_at=now,
            updated_at=now,
        ),
        credential=ProviderCredentialDAO(access_token="standalone-secret-token"),
        binding=ConnectorBindingDAO(
            connector_id="gmail",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            cached_actions=(action_spec,),
            created_at=now,
            updated_at=now,
        ),
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    await repository.close()

    agent: SloAgent = SloAgent(
        llm=FauxChatModel(responses=[FauxChatModel.assistant_message(content="ready")]),
        cwd=str(tmp_path),
    )
    try:
        assert "gmail_read_value" in {tool.name for tool in agent.tools}
    finally:
        await agent.close()


def _connector_error_content(*, error_type: str, error_code: str) -> str:
    """Return the exact model-visible content for a definite, handle-free connector failure."""
    return (
        f'Error: connector_action_failed: {{"error_type":"{error_type}","error_code":"{error_code}",'
        '"outcome_uncertain":false,"reconciliation_ids":{},"verification_hint":null}'
    )


async def _invoke_tool_call(
    *, tool: BaseTool, tool_call_id: str, arguments: dict[str, object]
) -> ToolMessage:
    """Invoke one assembled connector tool through ToolExecutor with a real call envelope."""
    executor: SequentialToolExecutor = SequentialToolExecutor(tools_by_name={tool.name: tool})
    plan: ToolExecutionPlanDAO = ToolExecutionPlanDAO(
        run_concurrently=False,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": tool_call_id, "name": tool.name, "args": arguments},
                concurrency_class=ToolConcurrencyClass.MUTATING,
            )
        ],
    )
    tool_messages: list[ToolMessage] = await executor.execute(plan=plan)
    return tool_messages[0]


async def test_session_default_tool_bundle_executes_connector_action_from_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run a persisted connector action through the lazy session's default tool bundle."""
    connectors_dir: Path = tmp_path / "session-connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    auth_file: Path = tmp_path / "auth" / "authentication.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text(
        json.dumps(
            {
                "providers": {
                    "openai": {
                        "provider": "openai",
                        "auth_type": "api_key",
                        "access_token": "session-test-openai-key",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SLO_AUTH_FILE", str(auth_file))
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    await repository.open()
    await repository.commit_connection_atomic(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="custom_provider",
            account_label="Session tool account",
            auth_method=ConnectorAuthMethod.API_TOKEN,
            status=ConnectorStatus.CONNECTED,
            created_at=now,
            updated_at=now,
        ),
        credential=ProviderCredentialDAO(access_token="session-secret-token"),
        binding=ConnectorBindingDAO(
            connector_id="custom_read",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            adapter_ref="tests.connectors.test_tool_factory:CustomReadConnector",
            cached_actions=(
                ConnectorActionSpecDAO(
                    action_id="read_value",
                    description="Read one persisted session value.",
                    action_class=ConnectorActionClass.READ,
                    input_json_schema={
                        "type": "object",
                        "properties": {"key": {"type": "string", "minLength": 1}},
                        "required": ["key"],
                        "additionalProperties": False,
                    },
                ),
            ),
            created_at=now,
            updated_at=now,
        ),
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    await repository.close()
    model: FauxChatModel = FauxChatModel(
        responses=[
            FauxChatModel.assistant_message(
                tool_calls=[
                    FauxChatModel.tool_call_dict(
                        name="custom_read_read_value",
                        args={"key": "session-value"},
                        call_id="session-read-call",
                    )
                ]
            ),
            FauxChatModel.assistant_message(content="Connector read complete."),
        ]
    )
    session: SloAgentSession = SloAgentSession.build(
        config=SessionConfigDAO(
            workdir=tmp_path,
            model_name="gpt-5.4",
            enable_history=False,
        )
    )
    try:
        with (
            patch(
                "src.agents.slo_agent.graph.LLMFactory.create",
                return_value=LLMBuildResult(llm=model, supports_explicit_caching=False),
            ),
            CredentialResolver.bind_build_credential(
                credential=CredentialDAO(
                    provider=ProviderName.OPENAI,
                    auth_type=AuthType.API_KEY,
                    access_token="session-test-openai-key",
                )
            ),
        ):
            events = [event async for event in session.invoke(text="Read the persisted connector value.")]

        tool_results = [event for event in events if event.kind == "tool_result"]
        assert len(tool_results) == 1
        assert tool_results[0].tool_call_id == "session-read-call"
        assert '"value":"session-value"' in str(tool_results[0].content)
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            audit_rows: list[tuple[str, str, str]] = database.execute(
                "SELECT action_id, decision, outcome FROM action_audit_log"
            ).fetchall()
        assert audit_rows == [("read_value", "allowed", AuditOutcome.SUCCEEDED.value)]
    finally:
        await session.close_agent_resources()


async def test_tool_executor_read_allow_returns_real_connector_result_from_sqlite(
    tmp_path: Path,
) -> None:
    """Reach a seeded action from executor call ID through SQLite authorization to ToolMessage."""
    adapter: RecordingReadConnector = RecordingReadConnector()
    connectors_dir: Path = tmp_path / "connectors"
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=RecordingReadRegistry(adapter=adapter),
        lock_manager=lock_manager,
        refresher=__import__(
            "src.connectors.auth.refresher", fromlist=["ConnectorTokenRefresher"]
        ).ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
    )
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    connection: ProviderConnectionDAO = ProviderConnectionDAO(
        connection_id=connection_id,
        provider_key="journey_provider",
        account_label="Journey account",
        auth_method=ConnectorAuthMethod.OAUTH_PKCE,
        status=ConnectorStatus.CONNECTED,
        granted_scopes=("journey.scope",),
        expires_at=None,
        created_at=now,
        updated_at=now,
    )
    binding: ConnectorBindingDAO = ConnectorBindingDAO(
        connector_id="journey_connector",
        connection_id=connection_id,
        transport_mode=ConnectorTransportMode.NATIVE,
        cached_actions=adapter.actions(),
        created_at=now,
        updated_at=now,
    )
    await repository.open()
    await repository.commit_connection_atomic(
        connection=connection,
        credential=ProviderCredentialDAO(access_token="journey-secret-token"),
        binding=binding,
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    await service.set_policy(
        connector_id="journey_connector",
        action_id="read_denied_value",
        mode=ActionPolicyMode.DENY,
    )
    await service.set_policy(
        connector_id="journey_connector",
        action_id="read_confirm_value",
        mode=ActionPolicyMode.CONFIRM,
    )
    await service.set_policy(
        connector_id="journey_connector",
        action_id="write_partial_value",
        mode=ActionPolicyMode.ALLOW,
    )
    await service.set_policy(
        connector_id="journey_connector",
        action_id="write_cancelled_value",
        mode=ActionPolicyMode.ALLOW,
    )
    await service.set_policy(
        connector_id="journey_connector",
        action_id="write_uncertain_value",
        mode=ActionPolicyMode.ALLOW,
    )
    await service.set_policy(
        connector_id="journey_connector",
        action_id="write_prepare_cancelled_value",
        mode=ActionPolicyMode.ALLOW,
    )
    await service.set_policy(
        connector_id="journey_connector",
        action_id="write_prepare_error_value",
        mode=ActionPolicyMode.ALLOW,
    )
    gate_holder: ConfirmationGateHolder = ConfirmationGateHolder()
    redactor: SecretRedactor = SecretRedactor(
        credentials=(ProviderCredentialDAO(access_token="journey-secret-token"),)
    )
    with redactor.activate():
        await _exercise_connector_tool_journey(
            adapter=adapter,
            repository=repository,
            service=service,
            gate_holder=gate_holder,
            connectors_dir=connectors_dir,
        )


def _build_journey_tools(*, service: ConnectorService, gate_holder: ConfirmationGateHolder) -> list[BaseTool]:
    """Build tools using the same read-only snapshot route as session assembly."""
    return ConnectorToolFactory.build_active_tools(
        service=service,
        gate_holder=gate_holder,
        existing_tool_names=frozenset(),
    )


async def _exercise_connector_tool_journey(
    *,
    adapter: RecordingReadConnector,
    repository: ConnectorMetadataRepository,
    service: ConnectorService,
    gate_holder: ConfirmationGateHolder,
    connectors_dir: Path,
) -> None:
    """Exercise execution, denial, confirmation, audit and FauxChatModel continuation."""
    tools = ConnectorToolFactory.build_active_tools(
        service=service,
        gate_holder=gate_holder,
        existing_tool_names=frozenset(),
    )
    with pytest.raises(ConnectorConfigError, match="duplicate_tool_name"):
        ConnectorToolFactory.build_active_tools(
            service=service,
            gate_holder=ConfirmationGateHolder(),
            existing_tool_names=frozenset({"journey_connector_read_value"}),
        )
    read_union_value_tool = next(tool for tool in tools if tool.name == "journey_connector_read_union_value")
    assert read_union_value_tool.args_schema is not None
    read_union_schema: type[BaseModel] = cast(type[BaseModel], read_union_value_tool.args_schema)
    read_union_schema.model_validate({"value": 11})
    read_union_schema.model_validate({"value": 2.5})
    with pytest.raises(ValidationError):
        read_union_schema.model_validate({"value": 1})
    read_value_tool = next(tool for tool in tools if tool.name == "journey_connector_read_value")
    assert read_value_tool.args_schema is not None
    read_value_schema: type[BaseModel] = cast(type[BaseModel], read_value_tool.args_schema)
    with pytest.raises(ValidationError):
        read_value_schema.model_validate({"key": "persisted-value", "count": 0})
    with pytest.raises(ValidationError):
        read_value_schema.model_validate({"key": "x", "count": 1})
    with pytest.raises(ValidationError):
        read_value_schema.model_validate({"key": "persisted-value", "count": 1, "extra": True})
    tool_executor: SequentialToolExecutor = SequentialToolExecutor(
        tools_by_name={tool.name: tool for tool in tools}
    )
    plan: ToolExecutionPlanDAO = ToolExecutionPlanDAO(
        run_concurrently=False,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={
                    "id": "call-read-1",
                    "name": "journey_connector_read_value",
                    "args": {"key": "persisted-value", "count": 1},
                },
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
            ToolCallEnvelopeDAO(
                source_index=1,
                call={
                    "id": "call-read-2",
                    "name": "journey_connector_read_other_value",
                    "args": {"key": "second-persisted-value", "count": 2},
                },
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
            ToolCallEnvelopeDAO(
                source_index=2,
                call={
                    "id": "call-mutate-headless",
                    "name": "journey_connector_write_value",
                    "args": {"key": "must-not-run", "count": 3},
                },
                concurrency_class=ToolConcurrencyClass.MUTATING,
            ),
            ToolCallEnvelopeDAO(
                source_index=3,
                call={
                    "id": "call-scope-denied",
                    "name": "journey_connector_read_missing_scope",
                    "args": {"key": "must-not-read", "count": 5},
                },
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
            ToolCallEnvelopeDAO(
                source_index=4,
                call={
                    "id": "call-policy-denied",
                    "name": "journey_connector_read_denied_value",
                    "args": {"key": "must-not-read", "count": 6},
                },
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
        ],
    )

    try:
        messages = await tool_executor.execute(plan=plan)

        assert [message.tool_call_id for message in messages] == [
            "call-read-1",
            "call-read-2",
            "call-mutate-headless",
            "call-scope-denied",
            "call-policy-denied",
        ]
        assert [message.status for message in messages] == [
            "success",
            "success",
            "error",
            "error",
            "error",
        ], [message.content for message in messages]
        assert '"value":"persisted-value"' in str(messages[0].content)
        assert '"value":"second-persisted-value"' in str(messages[1].content)
        assert "journey-secret-token" not in str(messages[0].content)
        assert str(messages[2].content) == _connector_error_content(
            error_type="ConnectorConfirmationDeniedError", error_code="confirmation_unavailable_headless"
        )
        assert str(messages[3].content) == _connector_error_content(
            error_type="ConnectorScopeError", error_code="required_scope_missing"
        )
        assert str(messages[4].content) == _connector_error_content(
            error_type="ConnectorPolicyDeniedError", error_code="action_policy_denied"
        )
        with pytest.raises(ConnectorNotConnectedError, match="connector_action_not_found"):
            await service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="journey_connector",
                    action_id="missing_action",
                    tool_call_id="call-missing-action",
                    arguments={"key": "not-dispatched", "count": 9},
                ),
                gate_holder=gate_holder,
            )
        assert adapter.prepare_calls == 0
        assert adapter.prepare_action_ids == []
        assert adapter.refresh_calls == 0
        assert adapter.execute_calls == [
            ("read_value", {"key": "persisted-value", "count": 1}, None),
            ("read_other_value", {"key": "second-persisted-value", "count": 2}, None),
        ]
        audit_connection: sqlite3.Connection = sqlite3.connect(repository.db_path)
        try:
            audit_rows: list[tuple[str, str, str]] = audit_connection.execute(
                "SELECT action_id, decision, outcome FROM action_audit_log WHERE connector_id = ?",
                ("journey_connector",),
            ).fetchall()
        finally:
            audit_connection.close()
        assert set(audit_rows) == {
            ("read_value", "allowed", "succeeded"),
            ("read_other_value", "allowed", "succeeded"),
            ("write_value", "denied_headless", "blocked"),
            ("read_missing_scope", "denied_scope", "blocked"),
            ("read_denied_value", "denied_policy", "blocked"),
            ("missing_action", "blocked_unavailable", "blocked"),
        }

        with pytest.raises(asyncio.CancelledError):
            await service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="journey_connector",
                    action_id="write_prepare_cancelled_value",
                    tool_call_id="call-prepare-cancelled",
                    arguments={"key": "cancel-before-dispatch", "count": 14},
                ),
                gate_holder=gate_holder,
            )
        assert adapter.execute_calls == [
            ("read_value", {"key": "persisted-value", "count": 1}, None),
            ("read_other_value", {"key": "second-persisted-value", "count": 2}, None),
        ]
        with sqlite3.connect(repository.db_path) as database:
            prepare_cancellation_audit: list[tuple[str, str, str]] = database.execute(
                "SELECT action_id, decision, outcome FROM action_audit_log WHERE action_id = ?",
                ("write_prepare_cancelled_value",),
            ).fetchall()
        assert prepare_cancellation_audit == [
            ("write_prepare_cancelled_value", "cancelled", AuditOutcome.CANCELLED.value)
        ]

        gate_holder.set_gate(gate=RecordingApprovalGate(mismatch_confirmation_id=True))
        read_confirm_tool: BaseTool = next(
            tool for tool in tools if tool.name == "journey_connector_read_confirm_value"
        )
        mismatch_message: ToolMessage = await _invoke_tool_call(
            tool=read_confirm_tool,
            tool_call_id="call-confirm-mismatch",
            arguments={"key": "approved-only-after-match", "count": 7},
        )
        assert mismatch_message.status == "error"
        assert str(mismatch_message.content) == _connector_error_content(
            error_type="ConnectorConfirmationDeniedError", error_code="confirmation_denied_or_mismatched"
        )
        assert [call[0] for call in adapter.execute_calls] == ["read_value", "read_other_value"]
        assert adapter.prepare_action_ids == ["write_prepare_cancelled_value", "read_confirm_value"]

        approval_gate: RecordingApprovalGate = RecordingApprovalGate()
        gate_holder.set_gate(gate=approval_gate)
        approved_message: ToolMessage = await _invoke_tool_call(
            tool=read_confirm_tool,
            tool_call_id="call-confirm-approved",
            arguments={"key": "approved-value", "count": 8},
        )
        assert approved_message.status == "success"
        assert len(approval_gate.requests) == 1
        assert approval_gate.requests[0].tool_call_id == "call-confirm-approved"
        assert approval_gate.requests[0].preview.content_sections[0].content == (
            '{"count":8,"key":"approved-value"}'
        )
        assert adapter.prepare_action_ids == [
            "write_prepare_cancelled_value",
            "read_confirm_value",
            "read_confirm_value",
        ]
        assert adapter.execute_calls[-1][0] == "read_confirm_value"
        assert adapter.execute_calls[-1][1] is None
        assert adapter.execute_calls[-1][2] is not None

        stale_gate: RecordingApprovalGate = RecordingApprovalGate(
            mutate_policy_during_approval=True,
            connector_service=service,
        )
        gate_holder.set_gate(gate=stale_gate)
        stale_message: ToolMessage = await _invoke_tool_call(
            tool=read_confirm_tool,
            tool_call_id="call-stale-authorization",
            arguments={"key": "stale-value", "count": 12},
        )
        assert stale_message.status == "error"
        assert str(stale_message.content) == _connector_error_content(
            error_type="ConnectorStaleAuthorizationError", error_code="authorization_changed_before_dispatch"
        )
        assert len(adapter.execute_calls) == 3
        with sqlite3.connect(repository.db_path) as database:
            stale_audit_rows: list[tuple[str, str]] = database.execute(
                "SELECT decision, outcome FROM action_audit_log " "WHERE action_id = ? AND decision = ?",
                ("read_confirm_value", "denied_stale"),
            ).fetchall()
        assert stale_audit_rows == [("denied_stale", AuditOutcome.BLOCKED.value)]

        prepare_error_tool: BaseTool = next(
            tool for tool in tools if tool.name == "journey_connector_write_prepare_error_value"
        )
        prepare_error_message: ToolMessage = await _invoke_tool_call(
            tool=prepare_error_tool,
            tool_call_id="call-prepare-error",
            arguments={"key": "prepare-failure", "count": 14},
        )
        assert prepare_error_message.status == "error"
        assert str(prepare_error_message.content) == _connector_error_content(
            error_type="ConnectorTransportError", error_code="[REDACTED]"
        )
        assert not any(call[0] == "write_prepare_error_value" for call in adapter.execute_calls)
        with sqlite3.connect(repository.db_path) as database:
            prepare_error_audit_rows: list[tuple[str, str, str]] = database.execute(
                "SELECT decision, outcome, summary_redacted FROM action_audit_log " "WHERE action_id = ?",
                ("write_prepare_error_value",),
            ).fetchall()
        assert len(prepare_error_audit_rows) == 1
        assert prepare_error_audit_rows[0][:2] == ("allowed", AuditOutcome.FAILED.value)
        assert "journey-secret-token" not in prepare_error_audit_rows[0][2]

        typed_error_message: ToolMessage = await _invoke_tool_call(
            tool=next(tool for tool in tools if tool.name == "journey_connector_read_error_value"),
            tool_call_id="call-safe-error",
            arguments={"key": "safe-error", "count": 9},
        )
        assert typed_error_message.status == "error"
        assert "journey-secret-token" not in str(typed_error_message.content)
        assert str(typed_error_message.content) == _connector_error_content(
            error_type="ConnectorTransportError", error_code="[REDACTED]"
        )
        unexpected_error_message: ToolMessage = await _invoke_tool_call(
            tool=next(tool for tool in tools if tool.name == "journey_connector_read_runtime_error"),
            tool_call_id="call-unexpected-error",
            arguments={"key": "unexpected-error", "count": 13},
        )
        assert unexpected_error_message.status == "error"
        assert "journey-secret-token" not in str(unexpected_error_message.content)
        assert str(unexpected_error_message.content) == _connector_error_content(
            error_type="ConnectorTransportError", error_code="connector_action_failed"
        )
        await _invoke_tool_call(
            tool=next(tool for tool in tools if tool.name == "journey_connector_write_partial_value"),
            tool_call_id="call-partial-write",
            arguments={"key": "partial-value", "count": 10},
        )
        try:
            await service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="journey_connector",
                    action_id="write_uncertain_value",
                    tool_call_id="call-uncertain-write",
                    arguments={"key": "uncertain-value", "count": 11},
                ),
                gate_holder=gate_holder,
            )
        except GmailUncertainWriteError as error:
            assert error.client_message_id == "<uncertain@example.test>"
        else:
            raise AssertionError("A possible provider write must retain its typed uncertainty")
        assert "journey-secret-token" not in str(approval_gate.requests[0].preview)
        with sqlite3.connect(repository.db_path) as database:
            terminal_outcomes: list[tuple[str, str, str, str]] = database.execute(
                "SELECT action_id, decision, outcome, summary_redacted FROM action_audit_log "
                "WHERE action_id IN ('write_partial_value', 'write_uncertain_value')"
            ).fetchall()
        assert {
            (action_id, decision, outcome)
            for action_id, decision, outcome, _summary_redacted in terminal_outcomes
        } == {
            ("write_partial_value", "allowed", AuditOutcome.PARTIAL.value),
            ("write_uncertain_value", "allowed", AuditOutcome.UNCERTAIN.value),
        }
        partial_audit_summary: str = next(
            summary_redacted
            for action_id, _decision, _outcome, summary_redacted in terminal_outcomes
            if action_id == "write_partial_value"
        )
        uncertain_audit_summary: str = next(
            summary_redacted
            for action_id, _decision, _outcome, summary_redacted in terminal_outcomes
            if action_id == "write_uncertain_value"
        )
        assert '"draft_id":"draft-partial"' in partial_audit_summary
        assert '"client_message_id":"<uncertain@example.test>"' in uncertain_audit_summary
        assert '"draft_id":"draft-uncertain"' in uncertain_audit_summary
        assert '"provider_id":"[REDACTED]"' in uncertain_audit_summary
        assert "journey-secret-token" not in uncertain_audit_summary

        with sqlite3.connect(repository.db_path) as database:
            database.execute(
                "CREATE TRIGGER reject_action_audit BEFORE INSERT ON action_audit_log "
                "BEGIN SELECT RAISE(ABORT, 'audit persistence unavailable'); END"
            )
        try:
            partial_without_audit: ConnectorActionResultDAO = await service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="journey_connector",
                    action_id="write_partial_value",
                    tool_call_id="call-partial-without-audit",
                    arguments={"key": "partial-known-effect", "count": 16},
                ),
                gate_holder=gate_holder,
            )
            assert partial_without_audit.write_outcome == "partial"
            assert partial_without_audit.audit_persisted is False
            assert partial_without_audit.reconciliation_ids == {"draft_id": "draft-partial"}

            try:
                await service.execute_action(
                    request=ConnectorActionRequestDAO(
                        connector_id="journey_connector",
                        action_id="write_uncertain_value",
                        tool_call_id="call-uncertain-without-audit",
                        arguments={"key": "uncertain-primary-error", "count": 17},
                    ),
                    gate_holder=gate_holder,
                )
            except GmailUncertainWriteError as error:
                assert error.client_message_id == "<uncertain@example.test>"
            else:
                raise AssertionError("Audit failure must preserve the primary uncertain-write error")

            with pytest.raises(asyncio.CancelledError) as cancellation_info:
                await service.execute_action(
                    request=ConnectorActionRequestDAO(
                        connector_id="journey_connector",
                        action_id="write_cancelled_value",
                        tool_call_id="call-cancelled-without-audit",
                        arguments={"key": "cancelled-primary-error", "count": 18},
                    ),
                    gate_holder=gate_holder,
                )
            assert getattr(cancellation_info.value, "reconciliation_ids", {}) == {
                "draft_id": "draft-cancelled"
            }
            assert adapter.execute_calls[-1][0] == "write_cancelled_value"
        finally:
            with sqlite3.connect(repository.db_path) as database:
                database.execute("DROP TRIGGER reject_action_audit")

        agent: SloAgent = SloAgent(
            llm=FauxChatModel(
                responses=[
                    FauxChatModel.assistant_message(
                        tool_calls=[
                            FauxChatModel.tool_call_dict(
                                name="journey_connector_read_value",
                                args={"key": "agent-value", "count": 4},
                                call_id="agent-read-call",
                            )
                        ]
                    ),
                    FauxChatModel.assistant_message(content="Read complete."),
                ]
            ),
            tools=tools,
            connector_service=service,
        )
        session: SloAgentSession = SloAgentSession(
            agent=agent,
            workdir=connectors_dir.parent,
            session_id="connector-tool-session",
            enable_history=False,
        )
        agent_events = [event async for event in session.invoke(text="Read the connected value.")]
        agent_tool_results = [event for event in agent_events if event.kind == "tool_result"]
        assert len(agent_tool_results) == 1
        assert agent_tool_results[0].tool_call_id == "agent-read-call"
        assert '"value":"agent-value"' in str(agent_tool_results[0].content)

        bridge_tool_result: object = await read_value_tool.ainvoke(
            {"key": "bridge-value", "count": 15},
            config=RunnableConfig(configurable={"slo_tool_call_id": "bridge-result-call"}),
        )
        assert isinstance(bridge_tool_result, str)
        bridge_result_payload: dict[str, object] = json.loads(bridge_tool_result)
        assert bridge_result_payload["data"] == {
            "token_echo": "[REDACTED]",
            "value": "bridge-value",
        }

    finally:
        await service.close()


_REAUTH_ACTIONS: tuple[tuple[str, ConnectorActionClass], ...] = (
    ("read_reauth_value", ConnectorActionClass.READ),
    ("write_reauth_known_inputs", ConnectorActionClass.MUTATING),
    ("write_reauth_unconfirmed_handle", ConnectorActionClass.MUTATING),
    ("write_reauth_after_create", ConnectorActionClass.MUTATING),
    ("write_reauth_after_create_reusing_input_value", ConnectorActionClass.MUTATING),
)


class PostDispatchReauthConnector(RecordingReadConnector):
    """Reject the admitted credential after dispatch, optionally after a provider created a record."""

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Declare the base journey actions plus the post-dispatch 401 actions."""
        key_schema: dict[str, object] = {
            "type": "object",
            "properties": {"key": {"type": "string", "minLength": 3, "maxLength": 30}},
            "required": ["key"],
            "additionalProperties": False,
        }
        return (
            *super().actions(),
            *(
                ConnectorActionSpecDAO(
                    action_id=action_id,
                    description=f"Dispatch {action_id} and observe a provider 401.",
                    action_class=action_class,
                    input_json_schema=key_schema,
                )
                for action_id, action_class in _REAUTH_ACTIONS
            ),
        )

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Record recovery IDs, then reject the credential; only declared partial writes prove an effect.

        ``write_reauth_unconfirmed_handle`` records a handle absent from the inputs without any committed
        effect, and ``write_reauth_after_create_reusing_input_value`` commits a record whose provider ID
        equals an input string, so neither ID values nor their novelty can decide the audit outcome.
        """
        if action_id not in {reauth_action for reauth_action, _class in _REAUTH_ACTIONS}:
            return await super().execute(
                context=context, action_id=action_id, arguments=arguments, prepared_action=prepared_action
            )
        self.execute_calls.append(
            (action_id, dict(arguments) if arguments is not None else None, prepared_action)
        )
        if prepared_action is not None:
            context.reconciliation_ids["target_key"] = str(
                json.loads(prepared_action.canonical_arguments_json)["key"]
            )
        if action_id == "write_reauth_unconfirmed_handle":
            context.reconciliation_ids["request_nonce"] = "adapter-nonce-7"
        committed_record_ids: dict[str, str] = {
            "write_reauth_after_create": "provider-created-record-42",
            "write_reauth_after_create_reusing_input_value": "known-key",
        }
        if action_id not in committed_record_ids:
            raise ConnectorReauthRequiredError("provider_unauthenticated")
        context.reconciliation_ids["created_record_id"] = committed_record_ids[action_id]
        raise ConnectorReauthRequiredAfterPartialWriteError(
            "provider_unauthenticated",
            reconciliation_ids=context.reconciliation_ids,
            verification_hint="Record created; reconnect, then inspect it instead of creating another.",
        )


@pytest.mark.parametrize(
    ("action_id", "expected_outcome", "expected_reconciliation_ids", "expected_error_type"),
    [
        ("read_reauth_value", AuditOutcome.FAILED, {}, "ConnectorReauthRequiredError"),
        (
            "write_reauth_known_inputs",
            AuditOutcome.FAILED,
            {"target_key": "known-key"},
            "ConnectorReauthRequiredError",
        ),
        (
            "write_reauth_unconfirmed_handle",
            AuditOutcome.FAILED,
            {"target_key": "known-key", "request_nonce": "adapter-nonce-7"},
            "ConnectorReauthRequiredError",
        ),
        (
            "write_reauth_after_create",
            AuditOutcome.PARTIAL,
            {"target_key": "known-key", "created_record_id": "provider-created-record-42"},
            "ConnectorReauthRequiredAfterPartialWriteError",
        ),
        (
            "write_reauth_after_create_reusing_input_value",
            AuditOutcome.PARTIAL,
            {"target_key": "known-key", "created_record_id": "known-key"},
            "ConnectorReauthRequiredAfterPartialWriteError",
        ),
    ],
)
async def test_post_dispatch_401_marks_connection_reauth_required_and_audits_known_effects_truthfully(
    *,
    tmp_path: Path,
    action_id: str,
    expected_outcome: AuditOutcome,
    expected_reconciliation_ids: dict[str, str],
    expected_error_type: str,
) -> None:
    """112.a.2 §5.4: a post-dispatch 401 transitions the connection via CAS and stops later admission.

    The audit is PARTIAL only when the adapter raises ``ConnectorReauthRequiredAfterPartialWriteError``,
    its explicit evidence that the provider committed part of the mutation. Recovery-ID values are never
    compared with the inputs, so a provider ID that collides with an input string stays PARTIAL and a
    novel handle without a declared effect stays FAILED.
    """
    adapter: PostDispatchReauthConnector = PostDispatchReauthConnector()
    connectors_dir: Path = tmp_path / "connectors"
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=RecordingReadRegistry(adapter=adapter),
        lock_manager=lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
    )
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    try:
        await repository.open()
        await repository.commit_connection_atomic(
            connection=ProviderConnectionDAO(
                connection_id=connection_id,
                provider_key="journey_provider",
                account_label="Journey account",
                auth_method=ConnectorAuthMethod.API_TOKEN,
                status=ConnectorStatus.CONNECTED,
                created_at=now,
                updated_at=now,
            ),
            credential=ProviderCredentialDAO(access_token="journey-secret-token"),
            binding=ConnectorBindingDAO(
                connector_id="journey_connector",
                connection_id=connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=adapter.actions(),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        seeded_connection, _seeded_credential = await repository.find_connection_and_credential_atomic(
            connection_id=connection_id
        )
        assert seeded_connection is not None
        await service.set_policy(
            connector_id="journey_connector", action_id=action_id, mode=ActionPolicyMode.ALLOW
        )
        tools_by_name: dict[str, BaseTool] = {
            tool.name: tool
            for tool in _build_journey_tools(service=service, gate_holder=ConfirmationGateHolder())
        }

        rejected_message: ToolMessage = await _invoke_tool_call(
            tool=tools_by_name[f"journey_connector_{action_id}"],
            tool_call_id="call-post-dispatch-401",
            arguments={"key": "known-key"},
        )
        later_message: ToolMessage = await _invoke_tool_call(
            tool=tools_by_name["journey_connector_read_value"],
            tool_call_id="call-after-reauth-required",
            arguments={"key": "must-not-dispatch", "count": 1},
        )
        stored_connection, _stored_credential = await repository.find_connection_and_credential_atomic(
            connection_id=connection_id
        )
        with sqlite3.connect(repository.db_path) as database:
            audit_rows: list[tuple[str, str, str, str]] = database.execute(
                "SELECT action_id, decision, outcome, summary_redacted FROM action_audit_log "
                "WHERE connector_id = 'journey_connector' ORDER BY rowid"
            ).fetchall()
    finally:
        await service.close()

    assert rejected_message.status == "error"
    rejected_payload: dict[str, object] = json.loads(
        str(rejected_message.content).removeprefix("Error: connector_action_failed: ")
    )
    assert rejected_payload["error_type"] == expected_error_type
    assert rejected_payload["error_code"] == "provider_unauthenticated"
    assert (rejected_payload["verification_hint"] is not None) is (expected_outcome is AuditOutcome.PARTIAL)
    assert rejected_payload["outcome_uncertain"] is False
    assert rejected_payload["reconciliation_ids"] == expected_reconciliation_ids
    assert "journey-secret-token" not in str(rejected_message.content)
    assert stored_connection is not None
    assert stored_connection.status is ConnectorStatus.REAUTH_REQUIRED
    assert stored_connection.security_version == seeded_connection.security_version + 1
    assert stored_connection.credential_version == seeded_connection.credential_version
    assert [call[0] for call in adapter.execute_calls] == [action_id]
    assert later_message.status == "error"
    assert [(row[0], row[1], row[2]) for row in audit_rows] == [
        (action_id, "allowed", expected_outcome.value),
        ("read_value", "blocked_unavailable", AuditOutcome.BLOCKED.value),
    ]
    assert audit_rows[0][3].startswith("provider_unauthenticated")


_REPO_ROOT: Path = Path(__file__).resolve().parents[2]


async def _run_cli_process(*, connectors_dir: Path, arguments: list[str]) -> tuple[int, str, str]:
    """Run the installed Typer app in a separate OS process against disposable connector state."""
    import os
    import sys

    cli_process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from src.cli.app import main; main()",
        *arguments,
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT), "SLO_CONNECTORS_DIR": str(connectors_dir)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(60.0):
        stdout, stderr = await cli_process.communicate()
    assert cli_process.returncode is not None
    return cli_process.returncode, stdout.decode("utf-8"), stderr.decode("utf-8")


class McpApiTokenCallbacks:
    """Supply one operator-entered MCP API token without a terminal."""

    def __init__(self, *, api_token: str) -> None:
        """Retain the token the operator would type at the hidden prompt."""
        self._api_token: str = api_token
        self.secret_prompts: list[str] = []

    async def present_authorization(self, *, presentation: object, is_graphical_host: bool) -> None:
        """Reject browser authorization because API-token MCP never opens one."""
        raise AssertionError("API-token MCP connect must not present an authorization URL")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Return the scripted token for the single hidden prompt."""
        self.secret_prompts.append(field_name)
        return self._api_token

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Reject visible prompts because MCP connect needs none."""
        raise AssertionError("MCP connect must not request visible text input")

    async def wait_for_manual_response(self) -> str:
        """Reject manual redirects because API-token MCP has none."""
        raise AssertionError("API-token MCP connect has no manual redirect")


async def test_cli_generic_mcp_connect_connects_open_server_when_http_auth_is_none(
    tmp_path: Path,
) -> None:
    """Connect an open HTTP MCP server from a CLI process, storing auth_method none and an empty credential."""
    from tests.connectors._mcp_conformance_server import McpConformanceServer

    connectors_dir: Path = tmp_path / "connectors"
    async with McpConformanceServer() as conformance_server:
        exit_code, _stdout, stderr = await _run_cli_process(
            connectors_dir=connectors_dir,
            arguments=[
                "connect",
                "my_mcp",
                "--mcp-http",
                conformance_server.url,
                "--mcp-auth",
                "none",
                "--mcp-read-action",
                "sample-read-item",
            ],
        )
    assert exit_code == 0, stderr
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        assert database.execute("SELECT COUNT(*) FROM connector_bindings").fetchone() == (1,)
        assert database.execute("SELECT auth_method FROM provider_connections").fetchall() == [("none",)]
        assert database.execute(
            "SELECT access_token, refresh_token, session_key, extra_secrets_json FROM provider_credentials"
        ).fetchall() == [(None, None, None, "{}")]


async def test_cli_generic_mcp_connect_skips_unusable_tool_with_a_stderr_warning(tmp_path: Path) -> None:
    """`slo connect --mcp-http` saves the usable tools and warns on stderr, never stdout, about the bad one."""
    from tests.connectors._mcp_conformance_server import McpConformanceServer

    connectors_dir: Path = tmp_path / "connectors"
    async with McpConformanceServer(bad_schema=True) as conformance_server:
        exit_code, stdout, stderr = await _run_cli_process(
            connectors_dir=connectors_dir,
            arguments=["connect", "my_mcp", "--mcp-http", conformance_server.url, "--mcp-auth", "none"],
        )
    assert exit_code == 0, stderr
    assert (
        'connector warning: skipped MCP tool "sample-bad-schema": unsupported_input_schema '
        "(allOf: [] should be non-empty)"
    ) in stderr.splitlines()
    assert "sample-bad-schema" not in stdout
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        (cached_actions_json,) = database.execute(
            "SELECT cached_actions_json FROM connector_bindings"
        ).fetchone()
    cached_tool_names: set[str] = {action["upstream_tool_name"] for action in json.loads(cached_actions_json)}
    assert "sample-read-item" in cached_tool_names and "sample-bad-schema" not in cached_tool_names


async def test_cli_generic_mcp_connect_still_fails_closed_when_stdio_auth_is_none(
    tmp_path: Path,
) -> None:
    """Keep unauthenticated stdio MCP fail-closed and persist nothing."""
    connectors_dir: Path = tmp_path / "connectors"
    exit_code, _stdout, stderr = await _run_cli_process(
        connectors_dir=connectors_dir,
        arguments=[
            "connect",
            "my_mcp",
            "--mcp-stdio",
            "python",
            "--mcp-auth",
            "none",
            "--mcp-read-action",
            "sample-read-item",
        ],
    )
    assert exit_code == 2, stderr
    assert "connector error: mcp_unauthenticated_model_contract_pending" in stderr
    if (connectors_dir / "connectors.db").exists():
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            assert database.execute("SELECT COUNT(*) FROM connector_bindings").fetchone() == (0,)


async def test_generic_mcp_connect_then_fresh_service_binds_refreshes_and_reads_from_sqlite(
    tmp_path: Path,
) -> None:
    """Connect via the CLI flag model, then bind, refresh and read MCP tools from a fresh service."""
    from src.cli.connector_dispatch import McpConnectOptionsDAO
    from src.connectors.dao import ConnectRequestDAO
    from src.connectors.mcp.adapter import McpBindingConfigDAO
    from src.connectors.registry import GENERIC_MCP_ADAPTER_REF
    from tests.connectors._mcp_conformance_server import McpConformanceServer

    connectors_dir: Path = tmp_path / "connectors"
    api_token: str = "mcp-api-token-for-journey"
    async with McpConformanceServer() as conformance_server:
        mcp_options: McpConnectOptionsDAO = McpConnectOptionsDAO(
            http_url=conformance_server.url,
            auth_mode="api_token",
            read_only_upstream_tools=("sample-read-item",),
            name_map_entries=("sampleCreateItem=create_item",),
            scope_entries=("create_item=items.write",),
        )
        connect_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        callbacks: McpApiTokenCallbacks = McpApiTokenCallbacks(api_token=api_token)
        try:
            await connect_service.connect(
                request=ConnectRequestDAO(
                    connector_id="my_mcp",
                    adapter_reference=GENERIC_MCP_ADAPTER_REF,
                    auth_method=mcp_options.connector_auth_method(),
                    config=mcp_options.to_binding_config(connector_id="my_mcp"),
                ),
                callbacks=callbacks,
            )
        finally:
            await connect_service.close()
        assert callbacks.secret_prompts == ["api_token"]
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            adapter_ref, config_json, cached_actions_json, security_version = database.execute(
                "SELECT adapter_ref, config_json, cached_actions_json, security_version "
                "FROM connector_bindings WHERE connector_id = 'my_mcp'"
            ).fetchone()
        assert adapter_ref == GENERIC_MCP_ADAPTER_REF
        binding_config: McpBindingConfigDAO = McpBindingConfigDAO.model_validate_json(config_json)
        assert binding_config.server.url == conformance_server.url
        assert binding_config.canonical_name_map == {"sampleCreateItem": "create_item"}
        assert binding_config.accepted_scope_sets_by_action == {"create_item": (("items.write",),)}
        assert api_token not in config_json + cached_actions_json

        fresh_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            connector_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
                service=fresh_service, gate_holder=ConfirmationGateHolder()
            )
            tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in connector_tools}
            assert ConnectorToolFactory.is_read_only_tool(tool=tools_by_name["my_mcp_sample_read_item"])
            assert not ConnectorToolFactory.is_read_only_tool(tool=tools_by_name["my_mcp_create_item"])

            refreshed_actions: tuple[ConnectorActionSpecDAO, ...] = await fresh_service.refresh_actions(
                connector_id="my_mcp"
            )
            assert "create_item" in {action.action_id for action in refreshed_actions}
            with sqlite3.connect(connectors_dir / "connectors.db") as database:
                (refreshed_security_version,) = database.execute(
                    "SELECT security_version FROM connector_bindings WHERE connector_id = 'my_mcp'"
                ).fetchone()
            assert refreshed_security_version == security_version + 1

            read_message: ToolMessage = await _invoke_tool_call(
                tool=tools_by_name["my_mcp_sample_read_item"],
                tool_call_id="call-mcp-read-after-restart",
                arguments={"item_id": "item-7"},
            )
            with sqlite3.connect(connectors_dir / "connectors.db") as database:
                read_audit_rows: list[tuple[str, str, str]] = database.execute(
                    "SELECT decision, outcome, summary_redacted FROM action_audit_log WHERE action_id = ?",
                    ("sample_read_item",),
                ).fetchall()
            assert read_message.status == "success", read_audit_rows
            assert "item-7" in str(read_message.content)
            assert api_token not in str(read_message.content)
            assert conformance_server.observed_authorization[-1] == f"Bearer {api_token}"
        finally:
            await fresh_service.close()


async def test_generic_mcp_reconnect_reuses_same_binding_and_rediscovers_changed_server(
    tmp_path: Path,
) -> None:
    """Reconnecting an API-token MCP binding keeps its discovered tools; a changed URL needs fresh auth.

    Each connect runs in a new ConnectorService against the same real SQLite store and local MCP servers.
    """
    from src.cli.connector_dispatch import McpConnectOptionsDAO
    from src.connectors.dao import ConnectRequestDAO
    from src.connectors.mcp.adapter import McpBindingConfigDAO
    from src.connectors.registry import GENERIC_MCP_ADAPTER_REF
    from tests.connectors._mcp_conformance_server import McpConformanceServer

    connectors_dir: Path = tmp_path / "connectors"

    async def connect_once(*, url: str, api_token: str) -> list[str]:
        """Run one connect in a new service and return the hidden prompts it requested."""
        mcp_options: McpConnectOptionsDAO = McpConnectOptionsDAO(
            http_url=url,
            auth_mode="api_token",
            read_only_upstream_tools=("sample-read-item",),
        )
        callbacks: McpApiTokenCallbacks = McpApiTokenCallbacks(api_token=api_token)
        connect_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            await connect_service.connect(
                request=ConnectRequestDAO(
                    connector_id="my_mcp",
                    adapter_reference=GENERIC_MCP_ADAPTER_REF,
                    auth_method=mcp_options.connector_auth_method(),
                    config=mcp_options.to_binding_config(connector_id="my_mcp"),
                ),
                callbacks=callbacks,
            )
        finally:
            await connect_service.close()
        return callbacks.secret_prompts

    def stored_binding() -> tuple[McpBindingConfigDAO, list[str]]:
        """Read the persisted binding config and cached upstream action IDs from SQLite."""
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            config_json, cached_actions_json = database.execute(
                "SELECT config_json, cached_actions_json FROM connector_bindings WHERE connector_id = 'my_mcp'"
            ).fetchone()
        return (
            McpBindingConfigDAO.model_validate_json(config_json),
            sorted(action["action_id"] for action in json.loads(cached_actions_json)),
        )

    async def read_through_fresh_service() -> ToolMessage:
        """Bind tools from SQLite in a new service and invoke the cached MCP read."""
        fresh_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            tools_by_name: dict[str, BaseTool] = {
                tool.name: tool
                for tool in ConnectorToolFactory.build_active_tools(
                    service=fresh_service, gate_holder=ConfirmationGateHolder()
                )
            }
            return await _invoke_tool_call(
                tool=tools_by_name["my_mcp_sample_read_item"],
                tool_call_id=f"call-mcp-read-{uuid4()}",
                arguments={"item_id": "item-9"},
            )
        finally:
            await fresh_service.close()

    async with McpConformanceServer() as first_server, McpConformanceServer() as second_server:
        assert await connect_once(url=first_server.url, api_token="first-mcp-token") == ["api_token"]
        first_config, first_actions = stored_binding()
        assert "sample_read_item" in first_actions

        assert await connect_once(url=first_server.url, api_token="unused-token") == []
        reused_config, reused_actions = stored_binding()
        assert reused_config == first_config
        assert reused_actions == first_actions
        reused_read: ToolMessage = await read_through_fresh_service()
        assert reused_read.status == "success", reused_read.content
        assert first_server.observed_authorization[-1] == "Bearer first-mcp-token"

        assert await connect_once(url=second_server.url, api_token="second-mcp-token") == ["api_token"]
        changed_config, changed_actions = stored_binding()
        assert changed_config.server.url == second_server.url
        assert changed_actions == first_actions
        changed_read: ToolMessage = await read_through_fresh_service()
        assert changed_read.status == "success", changed_read.content
        assert second_server.observed_authorization[-1] == "Bearer second-mcp-token"


@pytest.mark.parametrize(
    ("mcp_arguments", "forbidden_echo"),
    [
        (["--mcp-http", "https://example.test/mcp", "--mcp-stdio", "mcp-server"], None),
        (["--mcp-read-action", "sample-read-item"], None),
        (["--mcp-http", "https://example.test/mcp?token=cli-secret-value"], "cli-secret-value"),
        (["--mcp-stdio", "mcp-server", "--mcp-arg", "--token=cli-secret-value"], "cli-secret-value"),
        (["--mcp-http", "https://example.test/mcp", "--mcp-name-map", "missing-separator"], None),
        (["--mcp-http", "https://example.test/mcp", "--mcp-auth", "bearer"], None),
        (["--mcp-http", "https://example.test/mcp", "--adapter", "pkg.mod:Adapter"], None),
    ],
)
def test_cli_generic_mcp_connect_rejects_invalid_flags_before_persistence(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mcp_arguments: list[str],
    forbidden_echo: Optional[str],
) -> None:
    """Fail closed with exit code 2, no secret echo and no connector database for invalid MCP flags."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    result = CliRunner().invoke(app=cli_app, args=["connect", "my_mcp", *mcp_arguments])

    assert result.exit_code == 2, result.output
    assert "No such option" not in result.output
    assert "connector" in result.output
    if forbidden_echo is not None:
        assert forbidden_echo not in result.output
    assert not (connectors_dir / "connectors.db").exists()
