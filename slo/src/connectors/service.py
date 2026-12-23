"""Connector application service for eligibility, authentication and connection lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Literal, Optional, Protocol, cast, runtime_checkable
from uuid import UUID, uuid4

from src.connectors.auth.refresher import ConnectorTokenRefresher
from pydantic import BaseModel, ConfigDict, Field

from src.connectors.dao import (
    ActionPolicyDAO,
    ActionAuditEntryDAO,
    ActionConfirmationPreviewDAO,
    ConfirmationPreviewContentSectionDAO,
    ConfirmationPreviewFieldDAO,
    ActionPolicyMode,
    ActiveBindingSnapshotDAO,
    AdapterAuthRequestDAO,
    AuthResultDAO,
    BindingInspectionDAO,
    ConnectRequestDAO,
    ConnectionStatusDAO,
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    DisconnectResultDAO,
    AuthorizationSnapshotDAO,
    AuthorizationSnapshotFactsDAO,
    AuditDecision,
    AuditOutcome,
    PreparedActionDAO,
    AdapterPreparedActionDAO,
    canonical_json_bytes,
    EligibilityReportDAO,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    SessionLeaseTokenDAO,
    SessionPromotionJournalDAO,
    ensure_connector_config_free_of_secrets,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorBlockedDecisionError,
    ConnectorConfirmationDeniedError,
    ConnectorConfirmationOversizedError,
    ConnectorPolicyDeniedError,
    ConnectorBusyError,
    ConnectorConfigError,
    ConnectorDisabledError,
    ConnectorError,
    ConnectorModeMismatchError,
    ConnectorNotConnectedError,
    ConnectorReauthRequiredError,
    ConnectorReauthRequiredAfterPartialWriteError,
    ConnectorRevokeUnsupportedError,
    ConnectorScopeError,
    ConnectorSecurityError,
    ConnectorSharedAccountError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
    ConnectorUncertainWriteError,
    UnknownConnectorError,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import AuthCallbacksProtocol, ConnectorAdapter
from src.connectors.redactor import SecretRedactor
from src.connectors.registry import GENERIC_MCP_ADAPTER_REF, ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConnectorConfirmationGate,
    ConfirmationGateHolder,
    HeadlessFailClosedConfirmationGate,
)
from src.connectors.permissions.evaluator import (
    ConnectorPermissionEvaluator,
    EvaluatedAuthorizationDAO,
)

_ACTION_ID_RE: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_SESSION_PROVIDER_KEY_RE: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_POLICY_WILDCARDS: frozenset[str] = frozenset({"*read", "*mutating"})
_DEFAULT_CLOSE_TIMEOUT_SECONDS: float = 15.0


@runtime_checkable
class SessionLeaseProvidingAdapter(Protocol):
    """Expose a live native-session lease for teardown by the adapter that owns it."""

    def active_session_lease(self, *, connection_id: str) -> Optional[SessionLeaseTokenDAO]:
        """Return the held session lease for a warm client, if one exists."""
        ...


@runtime_checkable
class ActionDiscoveringAdapter(Protocol):
    """Adapter capability that rediscovers provider-advertised actions for a connected binding."""

    async def discover_actions(
        self, *, context: ConnectorExecutionContextDAO
    ) -> tuple[ConnectorActionSpecDAO, ...]:
        """Return the provider's current action declarations for the admitted connection."""
        ...

    async def close(self) -> None:
        """Release resources owned by this inert adapter instance."""
        ...


class ToolInputSchemaPolicy(Protocol):
    """Decide whether one action's input JSON Schema may be offered to the model."""

    def ensure_accepted(self, *, tool_name: str, schema: dict[str, object]) -> None:
        """Raise ``ConnectorConfigError("unsupported_input_schema")`` when the schema is not accepted."""
        ...


@runtime_checkable
class ToolInputSchemaPolicyOwningAdapter(Protocol):
    """Adapter capability that owns the input-schema policy for the actions it discovers.

    Adapters without it get the strict built-in connector schema policy.
    """

    def tool_input_schema_policy(self) -> ToolInputSchemaPolicy:
        """Return the policy that applies to this adapter's action schemas."""
        ...


class ConnectorActionRequestDAO(BaseModel):
    """Carry one model-generated connector call into the permission service."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Connector whose action is requested.")
    action_id: str = Field(description="Declared action selected by the model.")
    tool_call_id: str = Field(min_length=1, description="Opaque executor call identity.")
    arguments: dict[str, object] = Field(description="Validated model arguments for the action.")


class ConnectBaselineDAO(BaseModel):
    """Carry the connection generation captured before interactive authorization."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_connection_id: Optional[str] = Field(
        description="Existing connection UUID captured before authentication, if present."
    )
    expected_security_version: Optional[int] = Field(
        description="Connection security version captured before authentication, if present."
    )
    expected_credential_version: Optional[int] = Field(
        description="Credential version captured before authentication, if present."
    )
    expected_account_label: Optional[str] = Field(
        default=None, description="Verified account label used as the re-consent login hint."
    )
    expected_account_subject: Optional[str] = Field(
        description="Provider account subject captured before authentication, if present."
    )
    expected_auth_method: Optional[ConnectorAuthMethod] = Field(
        description="Auth method captured before authentication, if present."
    )
    target_connection_id: str = Field(description="Connection UUID reserved for this authentication attempt.")
    requested_scopes: tuple[str, ...] = Field(description="Sorted scopes requested for this connector.")
    union_scopes: tuple[str, ...] = Field(description="Scopes needed to preserve existing provider grants.")
    pre_wait_credential: Optional[ProviderCredentialDAO] = Field(
        description="Credential snapshot given only to adapter reauthentication."
    )
    staging_dir_name: Optional[str] = Field(
        description="Relative staging directory name for native sessions, when allocated."
    )


class ConnectorService:
    """Own cross-domain connector eligibility, auth, refresh, teardown and policy workflows."""

    def __init__(
        self,
        *,
        repository: ConnectorMetadataRepository,
        registry: ConnectorRegistry,
        lock_manager: ConnectorLockManager,
        refresher: ConnectorTokenRefresher,
        close_timeout_seconds: float = _DEFAULT_CLOSE_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """Bind the repository, adapter registry, lock owner and bounded lifecycle clock."""
        self._repository: ConnectorMetadataRepository = repository
        self._registry: ConnectorRegistry = registry
        self._lock_manager: ConnectorLockManager = lock_manager
        self._refresher: ConnectorTokenRefresher = refresher
        self._close_timeout_seconds: float = close_timeout_seconds
        self._clock: Callable[[], datetime] = clock
        self._warm_adapters_by_connection_id: dict[str, ConnectorAdapter] = {}
        self._closed: bool = False

    @classmethod
    def build(cls, *, connectors_dir: Optional[Path] = None) -> "ConnectorService":
        """Assemble a lazy service without creating files, lock directories or SQLite state.

        Args:
            connectors_dir (Optional[Path]): Explicit connector root. Defaults to configured SLO paths.

        Returns:
            ConnectorService: An unopened service with one repository, lock manager and refresher.
        """
        repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
        lock_manager: ConnectorLockManager = ConnectorLockManager(
            locks_dir=repository.connectors_dir / "locks"
        )
        refresher: ConnectorTokenRefresher = ConnectorTokenRefresher(
            repository=repository, lock_manager=lock_manager
        )
        return cls(
            repository=repository,
            registry=ConnectorRegistry(),
            lock_manager=lock_manager,
            refresher=refresher,
        )

    def inspect_eligibility(
        self,
        *,
        connector_id: str,
        acknowledged_risk: bool = False,
        descriptor: Optional[ConnectorDescriptorDAO] = None,
        context: Literal["connect", "runtime"] = "connect",
    ) -> EligibilityReportDAO:
        """Evaluate static built-in eligibility without opening files or persistence.

        WHO: CLI, TUI and lifecycle entry points call this before any database operation.
        WHEN: Before connect, status, or runtime admission for a built-in connector.

        Args:
            connector_id (str): Built-in connector identifier to evaluate.
            acknowledged_risk (bool): Whether an experimental risk was accepted. Defaults to ``False``.
            descriptor (Optional[ConnectorDescriptorDAO]): Already-resolved custom descriptor. Defaults to ``None``.
            context (Literal["connect", "runtime"]): Eligibility use. Defaults to ``"connect"``.

        Returns:
            EligibilityReportDAO: Pure eligibility state and safe reason for the connector.

        Raises:
            UnknownConnectorError: Neither a descriptor nor a built-in connector exists.
        """
        connector_descriptor: ConnectorDescriptorDAO = descriptor or self._registry.get_builtin_descriptor(
            connector_id=connector_id
        )
        if context == "connect" and self._registry.is_hidden_legacy_connector(connector_id=connector_id):
            return EligibilityReportDAO(
                connector_id=connector_descriptor.connector_id,
                provider_key=connector_descriptor.provider_key,
                eligible=False,
                state="disabled_by_default",
                reason="retired_connector",
            )
        if (
            connector_descriptor.is_experimental
            and os.environ.get(connector_descriptor.experimental_env_var or "") != "1"
        ):
            return EligibilityReportDAO(
                connector_id=connector_descriptor.connector_id,
                provider_key=connector_descriptor.provider_key,
                eligible=False,
                state="disabled_by_default",
                reason="disabled_by_default",
                required_env_var=connector_descriptor.experimental_env_var,
            )
        if context == "connect" and connector_descriptor.is_experimental and not acknowledged_risk:
            return EligibilityReportDAO(
                connector_id=connector_descriptor.connector_id,
                provider_key=connector_descriptor.provider_key,
                eligible=False,
                state="risk_acknowledgement_required",
                reason="risk_acknowledgement_required",
                required_env_var=connector_descriptor.experimental_env_var,
            )
        if connector_descriptor.blocked_decision_id is not None:
            blocked_state: Literal["blocked_on_decision_2", "blocked_decision"] = (
                "blocked_on_decision_2"
                if connector_descriptor.blocked_decision_id == "overview.open_decision_2"
                else "blocked_decision"
            )
            return EligibilityReportDAO(
                connector_id=connector_descriptor.connector_id,
                provider_key=connector_descriptor.provider_key,
                eligible=False,
                state=blocked_state,
                reason=blocked_state,
                blocking_decision_id=connector_descriptor.blocked_decision_id,
                required_env_var=connector_descriptor.experimental_env_var,
            )
        return EligibilityReportDAO(
            connector_id=connector_descriptor.connector_id,
            provider_key=connector_descriptor.provider_key,
            eligible=True,
            state="eligible",
            required_env_var=connector_descriptor.experimental_env_var,
        )

    def is_hidden_legacy_connector(self, *, connector_id: str) -> bool:
        """Return whether the registry retains this connector only for existing bindings."""
        return self._registry.is_hidden_legacy_connector(connector_id=connector_id)

    def get_connector_descriptor(self, *, connector_id: str) -> ConnectorDescriptorDAO:
        """Return the registry-owned descriptor for a built-in, including hidden legacy connectors."""
        return self._registry.get_builtin_descriptor(connector_id=connector_id)

    def inspect_binding_eligibility(
        self,
        *,
        binding: ConnectorBindingDAO,
        context: Literal["connect", "runtime"] = "runtime",
    ) -> EligibilityReportDAO:
        """Evaluate a persisted binding through this service's registry and eligibility owner.

        The descriptor comes from the same injected registry that resolves adapter calls,
        so custom registries remain authoritative during cached tool assembly.

        Args:
            binding (ConnectorBindingDAO): Persisted connector binding to inspect.
            context (Literal["connect", "runtime"]): Eligibility path. Defaults to ``"runtime"``.

        Returns:
            EligibilityReportDAO: Pure eligibility outcome without opening connector persistence.

        Raises:
            ConnectorError: The binding references an unknown or invalid custom adapter.
        """
        try:
            descriptor: ConnectorDescriptorDAO = self._registry.get_builtin_descriptor(
                connector_id=binding.connector_id
            )
        except UnknownConnectorError:
            adapter: ConnectorAdapter = self._resolve_adapter(
                connector_id=binding.connector_id,
                adapter_ref=binding.adapter_ref,
                config=binding.config,
            )
            descriptor = adapter.descriptor()
        return self.inspect_eligibility(
            connector_id=binding.connector_id,
            descriptor=descriptor,
            context=context,
        )

    @property
    def connectors_db_path(self) -> Path:
        """Return the path of ``connectors.db`` for operator display, without opening or creating it."""
        return self._repository.db_path

    async def connect(
        self, *, request: ConnectRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> ConnectionStatusDAO:
        """Authenticate or reuse one connector binding and persist its connection generation.

        WHO: CLI or TUI dispatch invokes this after building a typed ConnectRequestDAO.
        WHEN: After pure descriptor and eligibility checks, before refresh/status operations can use the binding.
        DATA FLOW: Resolves an inert adapter, captures a generation under provider lock, authenticates without it,
            then journals native-session promotion before committing connection, credential and binding atomically.
        LIFETIME: Owns staging through native-close confirmation and settles commit cancellation before cleanup.

        Args:
            request (ConnectRequestDAO): Validated connector identity, scopes, auth choice and safe config.
            callbacks (AuthCallbacksProtocol): Interactive UI callbacks consumed by the adapter.

        Returns:
            ConnectionStatusDAO: Safe status after a compatible reuse or atomic commit.

        Raises:
            ConnectorError: Eligibility, adapter, auth, generation or persistence conditions reject the operation.
            asyncio.CancelledError: Auth cancellation is re-raised after owned staging cleanup.
        """
        descriptor, adapter, adapter_reference = await self._resolve_connector_for_connect(request=request)
        self.inspect_eligibility(
            connector_id=request.connector_id,
            acknowledged_risk=request.acknowledged_risk,
            descriptor=descriptor,
        ).ensure_eligible()
        if adapter is None:
            raise UnknownConnectorError("unknown_connector")
        ensure_connector_config_free_of_secrets(config=request.config)
        self._ensure_auth_method_supported(descriptor=descriptor, auth_method=request.auth_method)
        await self._open_repository()
        baseline_or_status: ConnectBaselineDAO | ConnectionStatusDAO = (
            await self._capture_connect_baseline_or_reuse(
                request=request,
                descriptor=descriptor,
                adapter_reference=adapter_reference,
            )
        )
        if isinstance(baseline_or_status, ConnectionStatusDAO):
            return baseline_or_status
        baseline: ConnectBaselineDAO = baseline_or_status
        staging_session_dir: Optional[Path] = self._create_staging_session_dir(
            descriptor=descriptor,
            baseline=baseline,
        )
        try:
            auth_result: AuthResultDAO = await self._authenticate_with_operation_redactor(
                adapter=adapter,
                request=request,
                descriptor=descriptor,
                baseline=baseline,
                staging_session_dir=staging_session_dir,
                callbacks=callbacks,
            )
        except BaseException as error:
            self._delete_staging_session_dir_if_native_close_confirmed(
                descriptor=descriptor,
                staging_session_dir=staging_session_dir,
                error=error,
            )
            raise
        committed_status: ConnectionStatusDAO = (
            await self._promote_local_session_with_journal(
                request=request,
                descriptor=descriptor,
                adapter_reference=adapter_reference,
                auth_result=auth_result,
                baseline=baseline,
                staging_session_dir=staging_session_dir,
            )
            if descriptor.uses_local_session_dir
            else await self._commit_authenticated_connection(
                request=request,
                descriptor=descriptor,
                adapter_reference=adapter_reference,
                auth_result=auth_result,
                baseline=baseline,
            )
        )
        return committed_status.with_warnings(warnings=auth_result.warnings)

    async def status(self, *, connector_id: Optional[str] = None) -> list[ConnectionStatusDAO]:
        """Read connector status without creating a missing database.

        WHO: Operator-facing status commands call this method.
        WHEN: On explicit status requests; ineligible built-ins return before any repository open.

        Args:
            connector_id (Optional[str]): One connector to inspect, or all persisted active bindings.
                Defaults to ``None``.

        Returns:
            list[ConnectionStatusDAO]: Safe connection summaries with no credential fields.

        Raises:
            ConnectorError: Unknown custom adapters or unsafe persisted database state are rejected.
        """
        descriptor: Optional[ConnectorDescriptorDAO] = self._descriptor_for_status(connector_id=connector_id)
        if descriptor is not None:
            eligibility_report: EligibilityReportDAO = self.inspect_eligibility(
                connector_id=descriptor.connector_id,
                acknowledged_risk=True,
                descriptor=descriptor,
                context="runtime",
            )
            if not eligibility_report.eligible:
                return [self._build_ineligible_status(descriptor=descriptor, report=eligibility_report)]
        if not self._repository.db_path.exists():
            if descriptor is not None:
                return [self._build_not_connected_status(descriptor=descriptor)]
            return []
        active_snapshot = self._repository.read_active_snapshot_sync()
        matching_bindings = [
            active_binding
            for active_binding in active_snapshot.bindings
            if connector_id is None or active_binding.binding.connector_id == connector_id
        ]
        if descriptor is not None and not matching_bindings:
            return [self._build_not_connected_status(descriptor=descriptor)]
        return [
            self._build_connection_status(
                connector_id=active_binding.binding.connector_id,
                descriptor=self._descriptor_for_binding(active_binding.binding),
                connection=active_binding.connection,
                binding=active_binding.binding,
            )
            for active_binding in matching_bindings
        ]

    async def list_connector_statuses(self) -> list[ConnectionStatusDAO]:
        """List every built-in connector and every persisted custom connector with its state.

        WHO: The TUI connector list renders one row per returned status.
        WHEN: When the list opens and after each lifecycle action; never creates a missing database.

        Returns:
            list[ConnectionStatusDAO]: Built-ins in identifier order, then persisted custom connectors.
        """
        builtin_connector_ids: tuple[str, ...] = self._registry.builtin_names()
        builtin_statuses: list[ConnectionStatusDAO] = [
            builtin_status
            for connector_id in builtin_connector_ids
            for builtin_status in await self.status(connector_id=connector_id)
        ]
        custom_statuses: list[ConnectionStatusDAO] = [
            persisted_status
            for persisted_status in await self.status()
            if persisted_status.connector_id not in builtin_connector_ids
        ]
        return builtin_statuses + custom_statuses

    async def refresh(self, *, connector_id: str) -> ConnectionStatusDAO:
        """Force one provider refresh and return its committed connection status."""
        binding: Optional[ConnectorBindingDAO] = await self._find_binding(connector_id=connector_id)
        if binding is None:
            raise ConnectorNotConnectedError("connector_not_connected")
        descriptor, adapter = self._resolve_adapter_for_binding(binding=binding)
        self._warm_adapters_by_connection_id[binding.connection_id] = adapter
        connection, credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=binding.connection_id
        )
        if connection is None or credential is None:
            raise ConnectorNotConnectedError("connection_not_connected")
        refreshed_credential: ProviderCredentialDAO = await self._refresher.refresh_if_stale(
            connection_id=binding.connection_id,
            binding=binding,
            adapter=adapter,
            force=True,
        )
        refreshed_connection, _current_credential = (
            await self._repository.find_connection_and_credential_atomic(connection_id=binding.connection_id)
        )
        if refreshed_connection is None:
            raise ConnectorStaleAuthorizationError("connection_deleted_during_refresh")
        if refreshed_credential.credential_version != refreshed_connection.credential_version:
            raise ConnectorStaleAuthorizationError("connection_changed_during_refresh")
        return ConnectionStatusDAO(
            connector_id=connector_id,
            connection_id=refreshed_connection.connection_id,
            provider_key=refreshed_connection.provider_key,
            account_label=refreshed_connection.account_label,
            status=refreshed_connection.status.value,
            auth_method=refreshed_connection.auth_method,
            granted_scopes=refreshed_connection.granted_scopes,
            transport_mode=binding.transport_mode,
            expires_at=refreshed_connection.expires_at,
        )

    async def disconnect(
        self,
        *,
        connector_id: str,
        revoke_remote: bool = False,
        revoke_shared_account: bool = False,
    ) -> DisconnectResultDAO:
        """Remove one binding or revoke a shared provider connection with close-before-wipe ordering.

        WHO: Operator-facing disconnect and revoke commands call this lifecycle action.
        WHEN: After locating the binding; connection policy is re-read under lifecycle EX.
        DATA FLOW: Binding removal is atomic; full revoke marks non-admitting, best-effort revokes, closes,
            deletes local session state, then cascades persisted connection state.
        LIFETIME: Holds lifecycle lock until every owned close and filesystem deletion settles.

        Args:
            connector_id (str): Connector binding to disconnect or revoke.
            revoke_remote (bool): Whether to revoke provider credentials remotely. Defaults to ``False``.
            revoke_shared_account (bool): Whether to include sibling bindings in remote revoke. Defaults to ``False``.

        Returns:
            DisconnectResultDAO: Binding, shared-account and local cleanup outcome.

        Raises:
            ConnectorError: Shared-account safety or persisted lifecycle policy rejects the operation.
            asyncio.CancelledError: Cancellation propagates after close and filesystem operations settle.
        """
        binding: Optional[ConnectorBindingDAO] = await self._find_binding(connector_id=connector_id)
        if binding is None:
            return self._empty_disconnect_result(connector_id=connector_id)
        connection, _credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=binding.connection_id
        )
        if connection is None:
            return self._empty_disconnect_result(connector_id=connector_id)
        async with self._lock_manager.lifecycle_lock(connection_id=connection.connection_id, exclusive=True):
            return await self._disconnect_locked(
                connector_id=connector_id,
                original_binding=binding,
                connection=connection,
                revoke_remote=revoke_remote,
                revoke_shared_account=revoke_shared_account,
            )

    async def ensure_connector_id_available(self, *, connector_id: str) -> None:
        """Raise unless ``connector_id`` can be saved as a new server.

        Read only: it takes no lock, writes nothing and never creates, opens read-write or upgrades
        ``connectors.db``. It checks the reserved ids, then (only when the file exists) the read-only
        binding inspection. The provider-key check is left to ``register_pending_binding`` under the
        provider lock and to the commit CAS; for MCP the provider key equals the connector id, so the
        inspection already covers it.

        Args:
            connector_id (str): Candidate connector id.

        Raises:
            ConnectorConfigError: ``connector_id_reserved``, ``connector_already_registered``.
        """
        self._ensure_connector_id_not_reserved(connector_id=connector_id)
        if await self.inspect_bindings(connector_id=connector_id):
            raise ConnectorConfigError("connector_already_registered")

    async def register_pending_binding(self, *, request: ConnectRequestDAO) -> ConnectionStatusDAO:
        """Save a binding whose sign-in has not happened yet: status ``needs_login``, empty credential.

        No network I/O and no prompt. The id checks of ``ensure_connector_id_available`` are repeated under
        the provider lock with the read-write lookups, then one atomic commit writes the connection, an
        empty credential and the binding (no cached tools).

        Checks run in the order of spec 121 section 9.0.3: the auth method is set and supported by the
        requested adapter, then the id is not reserved, then (under the provider lock) not already bound.
        The supported methods come from the adapter ``request.adapter_reference`` names, never from a
        built-in that shares the id, so a reserved id with a valid request reports ``connector_id_reserved``.

        Args:
            request (ConnectRequestDAO): Connector id, adapter reference, expected auth method and config.
                ``auth_method`` must be set and listed in the adapter descriptor.

        Returns:
            ConnectionStatusDAO: The stored state, with status ``needs_login``.

        Raises:
            ConnectorConfigError: ``unsupported_auth_method``, ``connector_id_reserved``,
                ``connector_already_registered``, or an invalid adapter or config.
            ConnectorSecurityError: The config carries a secret.
            ConnectorStaleAuthorizationError: ``concurrent_first_connect_superseded`` (lost the commit CAS).
            UnknownConnectorError: ``unknown_connector`` when the request names no adapter reference.
        """
        if request.auth_method is None:
            raise ConnectorConfigError("unsupported_auth_method")
        adapter_reference: Optional[str] = request.adapter_reference
        descriptor: ConnectorDescriptorDAO = self._registry.resolve_custom_adapter(
            connector_id=request.connector_id, adapter_ref=adapter_reference, config=request.config
        ).descriptor()
        self._ensure_auth_method_supported(descriptor=descriptor, auth_method=request.auth_method)
        self._ensure_connector_id_not_reserved(connector_id=request.connector_id)
        self.inspect_eligibility(connector_id=request.connector_id, descriptor=descriptor).ensure_eligible()
        ensure_connector_config_free_of_secrets(config=request.config)
        await self._open_repository()
        async with self._lock_manager.provider_lock(provider_key=descriptor.provider_key):
            await self._ensure_connector_id_unbound_under_provider_lock(
                connector_id=request.connector_id, provider_key=descriptor.provider_key
            )
            now: datetime = self._clock()
            connection: ProviderConnectionDAO = ProviderConnectionDAO(
                connection_id=str(uuid4()),
                provider_key=descriptor.provider_key,
                account_label=descriptor.display_name,
                account_subject=None,
                auth_method=request.auth_method,
                status=ConnectorStatus.NEEDS_LOGIN,
                last_error_code=None,
                granted_scopes=(),
                expires_at=None,
                security_version=1,
                credential_version=1,
                created_at=now,
                updated_at=now,
            )
            binding: ConnectorBindingDAO = ConnectorBindingDAO(
                connector_id=request.connector_id,
                connection_id=connection.connection_id,
                transport_mode=descriptor.default_transport_mode,
                adapter_ref=adapter_reference,
                enabled=True,
                config=request.config,
                cached_actions=(),
                security_version=1,
                created_at=now,
                updated_at=now,
            )
            return await self._repository.commit_connection_atomic(
                connection=connection,
                credential=ProviderCredentialDAO.empty(credential_version=1),
                binding=binding,
                expected_connection_id=None,
                expected_security_version=None,
                expected_credential_version=None,
            )

    async def reset_binding_to_pending_login(self, *, connector_id: str) -> ConnectionStatusDAO:
        """Replace stored secrets with an empty credential and set ``needs_login``; keep binding and policies.

        Unlike a migration, this is a real change of who may do what, so it advances the connection
        security and credential versions and the binding security version: warm sessions and running
        tools see it as stale. Cached actions are cleared; the auth method is kept.

        Args:
            connector_id (str): Connector whose sign-in is forgotten.

        Returns:
            ConnectionStatusDAO: The stored state, with status ``needs_login``.

        Raises:
            ConnectorNotConnectedError: ``binding_not_connected`` (no binding, including one disconnected
                between the caller's read and this call).
            ConnectorBusyError: ``native_close_timeout`` (the warm adapter did not close in time).
            ConnectorStaleAuthorizationError: The connection changed during the call (CAS).
        """
        original_binding: Optional[ConnectorBindingDAO] = await self._find_binding(connector_id=connector_id)
        if original_binding is None:
            raise ConnectorNotConnectedError("binding_not_connected")
        original_connection, _credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=original_binding.connection_id
        )
        if original_connection is None:
            raise ConnectorNotConnectedError("binding_not_connected")
        async with self._lock_manager.provider_lock(provider_key=original_connection.provider_key):
            async with self._lock_manager.lifecycle_lock(
                connection_id=original_connection.connection_id, exclusive=True
            ):
                return await self._reset_binding_to_pending_login_locked(
                    connector_id=connector_id, connection_id=original_connection.connection_id
                )

    async def inspect_bindings(
        self, *, adapter_ref: Optional[str] = None, connector_id: Optional[str] = None
    ) -> list[BindingInspectionDAO]:
        """Return binding + connection pairs of any status, read only and without secret values.

        Args:
            adapter_ref (Optional[str]): Keep only bindings with this adapter reference.
            connector_id (Optional[str]): Keep only this connector id.

        Returns:
            list[BindingInspectionDAO]: Pairs sorted by connector id; ``[]`` when ``connectors.db`` does
                not exist (it is never created).
        """
        if not os.path.lexists(self._repository.db_path):
            return []
        return await self._repository.list_binding_inspections(
            adapter_ref=adapter_ref, connector_id=connector_id
        )

    async def set_policy(
        self, *, connector_id: str, action_id: str, mode: ActionPolicyMode
    ) -> ActionPolicyDAO:
        """Persist one action policy and advance binding security under lifecycle EX."""
        self._ensure_action_id(action_id=action_id)
        binding: Optional[ConnectorBindingDAO] = await self._find_binding(connector_id=connector_id)
        if binding is None:
            raise ConnectorNotConnectedError("connector_not_connected")
        async with self._lock_manager.lifecycle_lock(connection_id=binding.connection_id, exclusive=True):
            return await self._repository.set_policy_atomic(
                connector_id=connector_id,
                connection_id=binding.connection_id,
                action_id=action_id,
                mode=mode,
            )

    async def list_policies(self, *, connector_id: Optional[str] = None) -> list[ActionPolicyDAO]:
        """List stored policies in deterministic connector and action order."""
        await self._open_repository()
        return await self._repository.list_policies(connector_id=connector_id)

    async def refresh_actions(self, *, connector_id: str) -> tuple[ConnectorActionSpecDAO, ...]:
        """Rediscover, sanitize, validate and atomically publish one binding's cached action declarations.

        WHO: Operator lifecycle entry points refresh a discovered connector such as generic MCP.
        WHEN: After connect, once the provider's advertised actions may have changed.
        DATA FLOW: Credential refresh (refresh EX → lifecycle EX) settles first; discovery runs without
            holding lifecycle EX; publication re-reads both generations under lifecycle EX and bumps the
            binding security version so earlier snapshots and approvals become stale.

        Args:
            connector_id (str): Connected binding whose actions are rediscovered.

        Returns:
            tuple[ConnectorActionSpecDAO, ...]: Redacted declarations now cached for tool assembly.

        Raises:
            ConnectorNotConnectedError: No binding or connection exists.
            ConnectorConfigError: The adapter cannot discover actions or advertises unsupported schemas.
            ConnectorStaleAuthorizationError: Connection, credential or binding changed before publication.
            asyncio.CancelledError: Cancellation propagates without publishing.
        """
        await self._open_repository()
        binding: Optional[ConnectorBindingDAO] = await self._find_binding(connector_id=connector_id)
        if binding is None:
            raise ConnectorNotConnectedError("connector_not_connected")
        self.inspect_binding_eligibility(binding=binding).ensure_eligible()
        adapter: ConnectorAdapter = self._resolve_adapter(
            connector_id=binding.connector_id, adapter_ref=binding.adapter_ref, config=binding.config
        )
        if not isinstance(adapter, ActionDiscoveringAdapter):
            raise ConnectorConfigError("action_discovery_unsupported")
        try:
            refreshed_credential: ProviderCredentialDAO = await self._refresher.refresh_if_stale(
                connection_id=binding.connection_id, binding=binding, adapter=adapter
            )
            discovery_context: ConnectorExecutionContextDAO = await self._load_action_context(
                binding=binding, adapter=adapter, refresh=False
            )
            redactor: SecretRedactor = SecretRedactor(
                credentials=(refreshed_credential, discovery_context.credential)
            )
            with redactor.activate():
                discovered_actions: tuple[ConnectorActionSpecDAO, ...] = await adapter.discover_actions(
                    context=discovery_context
                )
            sanitized_actions: tuple[ConnectorActionSpecDAO, ...] = self._sanitize_discovered_actions(
                discovered_actions=discovered_actions,
                redactor=redactor,
                schema_policy=self._tool_input_schema_policy_of(adapter=adapter),
            )
            await self._publish_discovered_actions(
                discovery_context=discovery_context, sanitized_actions=sanitized_actions
            )
            return sanitized_actions
        finally:
            await adapter.close()

    def tool_input_schema_policy(self, *, binding: ConnectorBindingDAO) -> ToolInputSchemaPolicy:
        """Return the input-schema policy owned by the binding's adapter.

        Built-in connectors use the strict built-in policy without resolving an adapter; a custom
        adapter supplies its own policy when it owns one.

        Args:
            binding (ConnectorBindingDAO): Persisted binding whose cached actions are being bound.

        Returns:
            ToolInputSchemaPolicy: The policy that applies to the binding's action schemas.

        Raises:
            ConnectorError: The binding references an unknown or invalid custom adapter.
        """
        try:
            self._registry.get_builtin_descriptor(connector_id=binding.connector_id)
        except UnknownConnectorError:
            return self._tool_input_schema_policy_of(
                adapter=self._resolve_adapter(
                    connector_id=binding.connector_id,
                    adapter_ref=binding.adapter_ref,
                    config=binding.config,
                )
            )
        return self._strict_tool_input_schema_policy()

    @classmethod
    def _tool_input_schema_policy_of(cls, *, adapter: ConnectorAdapter) -> ToolInputSchemaPolicy:
        """Return the adapter's own schema policy, else the strict built-in policy."""
        if isinstance(adapter, ToolInputSchemaPolicyOwningAdapter):
            return adapter.tool_input_schema_policy()
        return cls._strict_tool_input_schema_policy()

    @staticmethod
    def _strict_tool_input_schema_policy() -> ToolInputSchemaPolicy:
        """Return the strict built-in connector schema policy."""
        from src.connectors.tools.factory import StrictToolInputSchemaPolicy

        return StrictToolInputSchemaPolicy()

    @staticmethod
    def _sanitize_discovered_actions(
        *,
        discovered_actions: tuple[ConnectorActionSpecDAO, ...],
        redactor: SecretRedactor,
        schema_policy: ToolInputSchemaPolicy,
    ) -> tuple[ConnectorActionSpecDAO, ...]:
        """Scrub discovered metadata and enforce the adapter's bounded tool-schema policy before caching."""
        sanitized_actions: tuple[ConnectorActionSpecDAO, ...] = tuple(
            ConnectorActionSpecDAO.model_validate(
                redactor.redact_payload(payload=action_spec.model_dump(mode="python"))
            )
            for action_spec in discovered_actions
        )
        for action_spec in sanitized_actions:
            schema_policy.ensure_accepted(
                tool_name=action_spec.upstream_tool_name or action_spec.action_id,
                schema=dict(action_spec.input_json_schema),
            )
        return sanitized_actions

    async def _publish_discovered_actions(
        self,
        *,
        discovery_context: ConnectorExecutionContextDAO,
        sanitized_actions: tuple[ConnectorActionSpecDAO, ...],
    ) -> None:
        """Publish discovery only if the generations it observed are still current under lifecycle EX."""
        observed_binding: ConnectorBindingDAO = discovery_context.binding
        async with self._lock_manager.lifecycle_lock(
            connection_id=observed_binding.connection_id, exclusive=True
        ):
            connection, credential = await self._repository.find_connection_and_credential_atomic(
                connection_id=observed_binding.connection_id
            )
            current_binding: Optional[ConnectorBindingDAO] = await self._repository.find_binding(
                connector_id=observed_binding.connector_id
            )
            generations_unchanged: bool = (
                connection is not None
                and credential is not None
                and current_binding is not None
                and connection.status is ConnectorStatus.CONNECTED
                and connection.security_version == discovery_context.connection.security_version
                and credential.credential_version == discovery_context.credential.credential_version
                and current_binding.connection_id == observed_binding.connection_id
                and current_binding.security_version == observed_binding.security_version
            )
            if not generations_unchanged:
                raise ConnectorStaleAuthorizationError("connector_changed_during_action_discovery")
            assert connection is not None and current_binding is not None
            await self._repository.upsert_binding_only(
                binding=current_binding.model_copy(
                    update={
                        "cached_actions": sanitized_actions,
                        "security_version": current_binding.security_version + 1,
                        "updated_at": self._clock(),
                    }
                ),
                expected_connection_security_version=connection.security_version,
            )

    def read_active_snapshot_sync(self):
        """Read cached active bindings synchronously without creating SQLite or reading credentials."""
        return self._repository.read_active_snapshot_sync()

    async def execute_action(
        self,
        *,
        request: "ConnectorActionRequestDAO",
        gate_holder: Optional[ConfirmationGateHolder] = None,
    ) -> ConnectorActionResultDAO:
        """Authorize, optionally confirm, revalidate and dispatch exactly one connector action.

        Stage A inspects eligibility and committed action facts before adapter preparation or provider I/O.
        READ+ALLOW passes raw arguments directly. Mutations and interactive READ+CONFIRM freeze one plan;
        headless CONFIRM is rejected before preparation. Final admission rechecks security under lifecycle SH.

        Args:
            request (ConnectorActionRequestDAO): One validated call from the connector tool bridge.
            gate_holder (Optional[ConfirmationGateHolder]): Live session confirmation gate, or headless denial.

        Returns:
            ConnectorActionResultDAO: Redacted provider result and truthful audit-persistence status.

        Raises:
            ConnectorError: Eligibility, policy, scope, preparation, confirmation or dispatch rejects the call.
            asyncio.CancelledError: Cancellation is audited best-effort and propagated after owned work settles.
        """
        eligibility_report: EligibilityReportDAO = self._inspect_action_eligibility(
            request=request, context="runtime"
        )
        if not eligibility_report.eligible:
            await self._record_action_audit_if_database_exists(
                request=request,
                action_class=ConnectorActionClass.MUTATING,
                decision="blocked_unavailable",
                outcome=AuditOutcome.BLOCKED,
                summary_redacted=eligibility_report.state,
            )
            eligibility_report.ensure_eligible()
        if not self._repository.db_path.exists():
            raise ConnectorNotConnectedError("connector_not_connected")
        await self._open_repository()
        try:
            initial_facts: Optional[AuthorizationSnapshotFactsDAO] = (
                await self._repository.find_authorization_snapshot(
                    connector_id=request.connector_id, action_id=request.action_id
                )
            )
        except ConnectorConfigError as error:
            if error.error_code != "corrupt_cached_metadata":
                raise
            await self._record_action_audit(
                request=request,
                connection_id=None,
                action_class=ConnectorActionClass.MUTATING,
                decision="blocked_unavailable",
                outcome=AuditOutcome.BLOCKED,
                summary_redacted="corrupt_cached_metadata",
            )
            raise
        if initial_facts is None:
            await self._record_action_audit(
                request=request,
                connection_id=None,
                action_class=ConnectorActionClass.MUTATING,
                decision="blocked_unavailable",
                outcome=AuditOutcome.BLOCKED,
                summary_redacted="connector_action_unavailable",
            )
            raise ConnectorNotConnectedError("connector_action_not_found")
        adapter: ConnectorAdapter = self._resolve_action_adapter(facts=initial_facts)
        descriptor: ConnectorDescriptorDAO = adapter.descriptor()
        self._inspect_action_eligibility(
            request=request, descriptor=descriptor, context="runtime"
        ).ensure_eligible()
        action_spec: ConnectorActionSpecDAO = initial_facts.action_spec
        evaluated_authorization: EvaluatedAuthorizationDAO = ConnectorPermissionEvaluator.evaluate(
            facts=initial_facts
        )
        decision: AuditDecision = await self._admit_action_stage_a(
            request=request,
            action_spec=action_spec,
            facts=initial_facts,
            evaluated_authorization=evaluated_authorization,
            gate_holder=gate_holder,
        )
        if evaluated_authorization.decision.outcome == "confirm_required" and gate_holder is not None:
            confirmation_gate: ConnectorConfirmationGate = gate_holder.current
        else:
            confirmation_gate = (
                gate_holder.current if gate_holder is not None else HeadlessFailClosedConfirmationGate()
            )
        initial_credential: Optional[ProviderCredentialDAO] = None
        prepared_action: Optional[PreparedActionDAO] = None
        if self._action_requires_preparation(action_spec=action_spec, decision=decision):
            try:
                action_context: ConnectorExecutionContextDAO = await self._load_action_context(
                    binding=initial_facts.binding,
                    adapter=adapter,
                    refresh=action_spec.requires_preparation_read,
                )
                initial_credential = action_context.credential
                adapter_prepared: AdapterPreparedActionDAO = await adapter.prepare_action(
                    context=action_context, action_id=request.action_id, arguments=request.arguments
                )
            except asyncio.CancelledError:
                await self._record_action_audit(
                    request=request,
                    connection_id=initial_facts.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision="cancelled",
                    outcome=AuditOutcome.CANCELLED,
                    summary_redacted="action_preparation_cancelled",
                )
                raise
            except ConnectorError as error:
                redactor: SecretRedactor = SecretRedactor(
                    credentials=(initial_credential,) if initial_credential is not None else ()
                )
                safe_error: ConnectorError = self._redact_connector_error(error=error, redactor=redactor)
                await self._record_action_audit(
                    request=request,
                    connection_id=initial_facts.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision=decision,
                    outcome=AuditOutcome.FAILED,
                    summary_redacted=redactor.redact_text(
                        text=safe_error.error_code or type(safe_error).__name__
                    ),
                )
                raise safe_error from None
            except Exception:
                await self._record_action_audit(
                    request=request,
                    connection_id=initial_facts.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision=decision,
                    outcome=AuditOutcome.FAILED,
                    summary_redacted="connector_action_preparation_failed",
                )
                raise ConnectorTransportError("connector_action_preparation_failed") from None
            if (
                adapter_prepared.connector_id != request.connector_id
                or adapter_prepared.action_id != request.action_id
            ):
                await self._record_action_audit(
                    request=request,
                    connection_id=initial_facts.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision=decision,
                    outcome=AuditOutcome.FAILED,
                    summary_redacted="prepared_action_identity_mismatch",
                )
                raise ConnectorConfigError("prepared_action_identity_mismatch")
            prepared_action = self._finalize_prepared_action(
                adapter_prepared=adapter_prepared,
                authorization_fingerprint=evaluated_authorization.snapshot.authorization_fingerprint,
                credentials=(initial_credential,),
            )
            if (
                evaluated_authorization.decision.outcome == "confirm_required"
                and prepared_action.confirmation_preview.is_oversized
            ):
                await self._record_action_audit(
                    request=request,
                    connection_id=initial_facts.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision="denied_oversized",
                    outcome=AuditOutcome.BLOCKED,
                    summary_redacted="confirmation_preview_oversized",
                )
                prepared_action.ensure_confirmable_size()
        if evaluated_authorization.decision.outcome == "confirm_required":
            assert prepared_action is not None
            try:
                await self._request_action_approval(
                    request=request,
                    action_spec=action_spec,
                    facts=initial_facts,
                    prepared_action=prepared_action,
                    gate=confirmation_gate,
                )
            except ConnectorConfirmationDeniedError:
                await self._record_action_audit(
                    request=request,
                    connection_id=initial_facts.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision="denied_user",
                    outcome=AuditOutcome.BLOCKED,
                    summary_redacted="confirmation_denied_or_mismatched",
                )
                raise
            post_approval_facts: Optional[AuthorizationSnapshotFactsDAO] = (
                await self._repository.find_authorization_snapshot(
                    connector_id=request.connector_id, action_id=request.action_id
                )
            )
            try:
                if post_approval_facts is None:
                    raise ConnectorStaleAuthorizationError("authorization_changed_after_confirmation")
                post_approval_authorization: EvaluatedAuthorizationDAO = (
                    ConnectorPermissionEvaluator.evaluate(facts=post_approval_facts)
                )
                self._ensure_authorization_unchanged(
                    initial_fingerprint=evaluated_authorization.snapshot.authorization_fingerprint,
                    current_authorization=post_approval_authorization,
                )
            except ConnectorStaleAuthorizationError:
                await self._record_action_audit(
                    request=request,
                    connection_id=initial_facts.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision="denied_stale",
                    outcome=AuditOutcome.BLOCKED,
                    summary_redacted="authorization_changed_after_confirmation",
                )
                raise
        return await self._dispatch_admitted_action(
            request=request,
            adapter=adapter,
            action_spec=action_spec,
            decision=decision,
            initial_authorization=evaluated_authorization,
            initial_facts=initial_facts,
            prepared_action=prepared_action,
            initial_credential=initial_credential,
        )

    def _inspect_action_eligibility(
        self,
        *,
        request: "ConnectorActionRequestDAO",
        descriptor: Optional[ConnectorDescriptorDAO] = None,
        context: Literal["connect", "runtime"] = "runtime",
    ) -> EligibilityReportDAO:
        """Check adapter and risk eligibility without opening connector persistence.

        Cached custom bindings supply their stored inert descriptor; built-ins resolve through
        the pure registry descriptor path. Neither branch constructs an adapter.
        """
        connector_descriptor: Optional[ConnectorDescriptorDAO] = descriptor
        if connector_descriptor is None:
            try:
                connector_descriptor = self._registry.get_builtin_descriptor(
                    connector_id=request.connector_id
                )
            except UnknownConnectorError:
                active_snapshot = self._repository.read_active_snapshot_sync()
                active_binding: Optional[ActiveBindingSnapshotDAO] = next(
                    (
                        candidate
                        for candidate in active_snapshot.bindings
                        if candidate.binding.connector_id == request.connector_id
                    ),
                    None,
                )
                if active_binding is None:
                    raise ConnectorNotConnectedError("connector_not_connected")
                custom_adapter: ConnectorAdapter = self._resolve_adapter(
                    connector_id=active_binding.binding.connector_id,
                    adapter_ref=active_binding.binding.adapter_ref,
                    config=active_binding.binding.config,
                )
                connector_descriptor = custom_adapter.descriptor()
        return self.inspect_eligibility(
            connector_id=request.connector_id,
            acknowledged_risk=False,
            descriptor=connector_descriptor,
            context=context,
        )

    async def _admit_action_stage_a(
        self,
        *,
        request: ConnectorActionRequestDAO,
        action_spec: ConnectorActionSpecDAO,
        facts: AuthorizationSnapshotFactsDAO,
        evaluated_authorization: EvaluatedAuthorizationDAO,
        gate_holder: Optional[ConfirmationGateHolder],
    ) -> AuditDecision:
        """Reject Layer 1, Layer 2 and headless confirmation before preparation or provider I/O."""
        permission_decision = evaluated_authorization.decision
        if permission_decision.outcome in {"blocked_unavailable", "denied_scope", "denied_policy"}:
            audit_decision: AuditDecision = cast(AuditDecision, permission_decision.outcome)
            await self._record_action_audit(
                request=request,
                connection_id=facts.connection.connection_id,
                action_class=action_spec.action_class,
                decision=audit_decision,
                outcome=AuditOutcome.BLOCKED,
                summary_redacted=permission_decision.outcome,
            )
            if permission_decision.outcome == "denied_scope":
                raise ConnectorScopeError("required_scope_missing")
            if permission_decision.outcome == "denied_policy":
                raise ConnectorPolicyDeniedError("action_policy_denied")
            raise ConnectorNotConnectedError("connector_unavailable")
        if permission_decision.outcome == "confirm_required":
            confirmation_gate: ConnectorConfirmationGate = (
                gate_holder.current if gate_holder is not None else HeadlessFailClosedConfirmationGate()
            )
            if not confirmation_gate.is_interactive:
                await self._record_action_audit(
                    request=request,
                    connection_id=facts.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision="denied_headless",
                    outcome=AuditOutcome.BLOCKED,
                    summary_redacted="interactive_confirmation_unavailable",
                )
                raise ConnectorConfirmationDeniedError("confirmation_unavailable_headless")
            return "confirmed"
        return "allowed"

    @staticmethod
    def _action_requires_preparation(*, action_spec: ConnectorActionSpecDAO, decision: AuditDecision) -> bool:
        """Prepare mutations and interactive confirmations once, never READ+ALLOW."""
        return action_spec.action_class is ConnectorActionClass.MUTATING or decision == "confirmed"

    def _resolve_action_adapter(self, *, facts: AuthorizationSnapshotFactsDAO) -> ConnectorAdapter:
        """Resolve the adapter registered for the already-committed binding."""
        adapter: ConnectorAdapter = self._resolve_adapter(
            connector_id=facts.binding.connector_id,
            adapter_ref=facts.binding.adapter_ref,
            config=facts.binding.config,
        )
        self._warm_adapters_by_connection_id[facts.connection.connection_id] = adapter
        return adapter

    async def _load_action_context(
        self,
        *,
        binding: ConnectorBindingDAO,
        adapter: ConnectorAdapter,
        refresh: bool,
    ) -> ConnectorExecutionContextDAO:
        """Load the current credential generation and refresh it before any provider action."""
        credential: Optional[ProviderCredentialDAO] = await self._repository.find_credential(
            connection_id=binding.connection_id
        )
        if credential is None:
            raise ConnectorNotConnectedError("connector_credential_not_found")
        if refresh:
            credential = await self._refresher.refresh_if_stale(
                connection_id=binding.connection_id, binding=binding, adapter=adapter
            )
        connection, current_credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=binding.connection_id
        )
        current_binding: Optional[ConnectorBindingDAO] = await self._repository.find_binding(
            connector_id=binding.connector_id
        )
        if connection is None or current_credential is None or current_binding is None:
            raise ConnectorNotConnectedError("connector_action_state_missing")
        return ConnectorExecutionContextDAO(
            connection=connection,
            binding=current_binding,
            credential=current_credential,
            reconciliation_ids={},
        )

    def _finalize_prepared_action(
        self,
        *,
        adapter_prepared: AdapterPreparedActionDAO,
        authorization_fingerprint: str,
        credentials: tuple[ProviderCredentialDAO, ...],
    ) -> PreparedActionDAO:
        """Redact and recompute every preview metric before sealing the integrity digest."""
        self._ensure_canonical_json(text=adapter_prepared.canonical_arguments_json)
        self._ensure_canonical_json(text=adapter_prepared.wire_plan_json)
        redactor: SecretRedactor = SecretRedactor(credentials=credentials)
        confirmation_preview: ActionConfirmationPreviewDAO = self._redact_confirmation_preview(
            preview=adapter_prepared.confirmation_preview, redactor=redactor
        )
        audit_summary_redacted: str = redactor.redact_text(text=adapter_prepared.audit_summary_redacted)[:512]
        prepared_values: dict[str, object] = {
            "connector_id": adapter_prepared.connector_id,
            "action_id": adapter_prepared.action_id,
            "canonical_arguments_json": adapter_prepared.canonical_arguments_json,
            "wire_plan_json": adapter_prepared.wire_plan_json,
            "wire_plan_steps": adapter_prepared.wire_plan_steps,
            "authorization_fingerprint": authorization_fingerprint,
            "confirmation_preview": confirmation_preview,
            "audit_summary_redacted": audit_summary_redacted,
        }
        payload_sha256: str = hashlib.sha256(
            canonical_json_bytes(
                value=(
                    prepared_values["connector_id"],
                    prepared_values["action_id"],
                    prepared_values["canonical_arguments_json"],
                    prepared_values["wire_plan_json"],
                    prepared_values["wire_plan_steps"],
                    confirmation_preview,
                )
            )
        ).hexdigest()
        return PreparedActionDAO(
            connector_id=adapter_prepared.connector_id,
            action_id=adapter_prepared.action_id,
            canonical_arguments_json=adapter_prepared.canonical_arguments_json,
            wire_plan_json=adapter_prepared.wire_plan_json,
            wire_plan_steps=adapter_prepared.wire_plan_steps,
            authorization_fingerprint=authorization_fingerprint,
            confirmation_preview=confirmation_preview,
            audit_summary_redacted=audit_summary_redacted,
            payload_sha256=payload_sha256,
        )

    @staticmethod
    def _ensure_canonical_json(*, text: str) -> None:
        """Reject malformed or non-finite adapter JSON before freezing a dispatch plan."""

        def reject_constant(*, value: str) -> None:
            """Reject NaN and infinities which are not finite JSON values."""
            raise ValueError(f"non_finite_json:{value}")

        try:
            parsed_value: object = json.loads(text, parse_constant=lambda value: reject_constant(value=value))
            if canonical_json_bytes(value=parsed_value).decode("utf-8") != text:
                raise ValueError("non_canonical_json")
        except (TypeError, ValueError, json.JSONDecodeError):
            raise ConnectorConfigError("invalid_prepared_action_json") from None

    @staticmethod
    def _redact_confirmation_preview(
        *, preview: ActionConfirmationPreviewDAO, redactor: SecretRedactor
    ) -> ActionConfirmationPreviewDAO:
        """Recompute all preview counts and content digests after secret removal."""
        target_fields: tuple[ConfirmationPreviewFieldDAO, ...] = tuple(
            ConfirmationPreviewFieldDAO(
                label=redactor.redact_text(text=field.label),
                value=redactor.redact_text(text=field.value),
            )
            for field in preview.target_fields
        )
        content_sections: tuple[ConfirmationPreviewContentSectionDAO, ...] = tuple(
            ConfirmationPreviewContentSectionDAO(
                title=redactor.redact_text(text=section.title),
                content=redactor.redact_text(text=section.content),
                content_format=section.content_format,
                char_count=len(redactor.redact_text(text=section.content)),
                byte_count=len(redactor.redact_text(text=section.content).encode("utf-8")),
                content_sha256=hashlib.sha256(
                    redactor.redact_text(text=section.content).encode("utf-8")
                ).hexdigest(),
            )
            for section in preview.content_sections
        )
        preview_parts: list[str] = [redactor.redact_text(text=preview.headline)]
        preview_parts.extend(f"{field.label}: {field.value}" for field in target_fields)
        preview_parts.extend(f"{section.title}: {section.content}" for section in content_sections)
        total_chars: int = sum(len(part) for part in preview_parts)
        total_bytes: int = sum(len(part.encode("utf-8")) for part in preview_parts)
        return ActionConfirmationPreviewDAO(
            headline=redactor.redact_text(text=preview.headline),
            target_fields=target_fields,
            content_sections=content_sections,
            total_chars=total_chars,
            total_bytes=total_bytes,
            is_oversized=total_chars > preview.oversized_cap_chars,
        )

    async def _request_action_approval(
        self,
        *,
        request: ConnectorActionRequestDAO,
        action_spec: ConnectorActionSpecDAO,
        facts: AuthorizationSnapshotFactsDAO,
        prepared_action: PreparedActionDAO,
        gate: ConnectorConfirmationGate,
    ) -> ApprovalResultDAO:
        """Ask the live gate to approve the exact frozen action and preserve cancellation."""
        confirmation_request: ActionConfirmationRequestDAO = ActionConfirmationRequestDAO(
            confirmation_id=str(uuid4()),
            tool_call_id=request.tool_call_id,
            connector_id=request.connector_id,
            action_id=request.action_id,
            account_label=facts.connection.account_label,
            action_class=action_spec.action_class,
            payload_sha256=prepared_action.payload_sha256,
            authorization_fingerprint=prepared_action.authorization_fingerprint,
            preview=prepared_action.confirmation_preview,
        )
        try:
            approval_result: ApprovalResultDAO = await gate.request_approval(request=confirmation_request)
            self._ensure_approval_matches(
                approval_result=approval_result,
                request=request,
                prepared_action=prepared_action,
                confirmation_id=confirmation_request.confirmation_id,
            )
            return approval_result
        except asyncio.CancelledError:
            await self._record_action_audit(
                request=request,
                connection_id=facts.connection.connection_id,
                action_class=action_spec.action_class,
                decision="cancelled",
                outcome=AuditOutcome.CANCELLED,
                summary_redacted="confirmation_cancelled",
            )
            raise

    async def _dispatch_admitted_action(
        self,
        *,
        request: ConnectorActionRequestDAO,
        adapter: ConnectorAdapter,
        action_spec: ConnectorActionSpecDAO,
        decision: AuditDecision,
        initial_authorization: EvaluatedAuthorizationDAO,
        initial_facts: AuthorizationSnapshotFactsDAO,
        prepared_action: Optional[PreparedActionDAO],
        initial_credential: Optional[ProviderCredentialDAO],
    ) -> ConnectorActionResultDAO:
        """Refresh, revalidate under lifecycle SH, dispatch once and persist truthful outcome."""
        try:
            action_context: ConnectorExecutionContextDAO = await self._load_action_context(
                binding=initial_facts.binding,
                adapter=adapter,
                refresh=True,
            )
        except asyncio.CancelledError:
            await self._record_action_audit(
                request=request,
                connection_id=initial_facts.connection.connection_id,
                action_class=action_spec.action_class,
                decision="cancelled",
                outcome=AuditOutcome.CANCELLED,
                summary_redacted="action_admission_cancelled",
            )
            raise
        except ConnectorError as error:
            safe_error: ConnectorError = self._redact_connector_error(
                error=error,
                redactor=SecretRedactor(
                    credentials=(initial_credential,) if initial_credential is not None else ()
                ),
            )
            await self._record_action_audit(
                request=request,
                connection_id=initial_facts.connection.connection_id,
                action_class=action_spec.action_class,
                decision=decision,
                outcome=AuditOutcome.FAILED,
                summary_redacted=safe_error.error_code or type(safe_error).__name__,
            )
            raise safe_error from None
        except Exception:
            await self._record_action_audit(
                request=request,
                connection_id=initial_facts.connection.connection_id,
                action_class=action_spec.action_class,
                decision=decision,
                outcome=AuditOutcome.FAILED,
                summary_redacted="connector_action_admission_failed",
            )
            raise ConnectorTransportError("connector_action_admission_failed") from None
        credentials: tuple[ProviderCredentialDAO, ...] = (action_context.credential,)
        if initial_credential is not None:
            credentials = (initial_credential, action_context.credential)
        action_arguments: Optional[dict[str, object]] = request.arguments if prepared_action is None else None
        PreparedActionDAO.validate_dispatch_contract(
            action_class=action_spec.action_class,
            arguments=action_arguments,
            prepared_action=prepared_action,
        )
        current_facts: AuthorizationSnapshotFactsDAO = await self._admit_dispatch_under_lifecycle_lock(
            request=request,
            action_spec=action_spec,
            decision=decision,
            initial_authorization=initial_authorization,
            action_context=action_context,
            prepared_action=prepared_action,
        )
        action_context = action_context.model_copy(
            update={"binding": current_facts.binding, "connection": current_facts.connection}
        )
        action_context.reconciliation_ids.clear()
        redactor: SecretRedactor = SecretRedactor(credentials=credentials)
        try:
            with redactor.activate():
                action_result: ConnectorActionResultDAO = await adapter.execute(
                    context=action_context,
                    action_id=request.action_id,
                    arguments=action_arguments,
                    prepared_action=prepared_action,
                )
        except asyncio.CancelledError as error:
            audit_outcome: AuditOutcome = (
                AuditOutcome.UNCERTAIN
                if action_spec.action_class is ConnectorActionClass.MUTATING
                else AuditOutcome.CANCELLED
            )
            execution_reconciliation_ids: dict[str, str] = self._merge_execution_reconciliation_ids(
                execution_context=action_context,
                observed_ids=getattr(error, "reconciliation_ids", {}),
            )
            redacted_reconciliation_ids: dict[str, str] = cast(
                dict[str, str], redactor.redact_payload(payload=execution_reconciliation_ids)
            )
            await self._record_action_audit(
                request=request,
                connection_id=action_context.connection.connection_id,
                action_class=action_spec.action_class,
                decision=decision,
                outcome=audit_outcome,
                summary_redacted=self._audit_summary_with_reconciliation_ids(
                    summary="cancelled_after_dispatch",
                    reconciliation_ids=redacted_reconciliation_ids,
                ),
            )
            raise
        except ConnectorError as error:
            safe_error_code: str = redactor.redact_text(text=error.error_code or type(error).__name__)
            failed_reconciliation_ids: dict[str, str] = self._merge_execution_reconciliation_ids(
                execution_context=action_context,
                observed_ids=getattr(error, "reconciliation_ids", {}),
            )
            error_reconciliation_ids: dict[str, str] = cast(
                dict[str, str], redactor.redact_payload(payload=failed_reconciliation_ids)
            )
            error_audit_outcome: AuditOutcome = self._post_dispatch_error_outcome(
                error=error,
                action_class=action_spec.action_class,
            )
            try:
                if isinstance(error, ConnectorReauthRequiredError):
                    await self._mark_admitted_connection_reauth_required(
                        action_context=action_context, error_code=safe_error_code
                    )
            finally:
                await self._record_action_audit(
                    request=request,
                    connection_id=action_context.connection.connection_id,
                    action_class=action_spec.action_class,
                    decision=decision,
                    outcome=error_audit_outcome,
                    summary_redacted=self._audit_summary_with_reconciliation_ids(
                        summary=safe_error_code,
                        reconciliation_ids=error_reconciliation_ids,
                    ),
                )
            if failed_reconciliation_ids:
                setattr(error, "reconciliation_ids", failed_reconciliation_ids)
            raise self._redact_connector_error(error=error, redactor=redactor) from None
        except Exception:
            await self._record_action_audit(
                request=request,
                connection_id=action_context.connection.connection_id,
                action_class=action_spec.action_class,
                decision=decision,
                outcome=AuditOutcome.FAILED,
                summary_redacted="connector_action_failed",
            )
            raise ConnectorTransportError("connector_action_failed") from None
        combined_reconciliation_ids: dict[str, str] = self._merge_execution_reconciliation_ids(
            execution_context=action_context,
            observed_ids=action_result.reconciliation_ids,
        )
        action_result_with_reconciliation_ids: ConnectorActionResultDAO = action_result.model_copy(
            update={"reconciliation_ids": combined_reconciliation_ids}
        )
        sanitized_result: ConnectorActionResultDAO = self._redact_action_result(
            action_result=action_result_with_reconciliation_ids, redactor=redactor
        )
        audit_persisted: bool = await self._record_action_audit(
            request=request,
            connection_id=action_context.connection.connection_id,
            action_class=action_spec.action_class,
            decision=decision,
            outcome=sanitized_result.to_audit_outcome(),
            summary_redacted=self._audit_summary_with_reconciliation_ids(
                summary=sanitized_result.summary,
                reconciliation_ids=sanitized_result.reconciliation_ids,
            ),
        )
        if audit_persisted:
            return sanitized_result
        return sanitized_result.model_copy(update={"audit_persisted": False})

    async def _admit_dispatch_under_lifecycle_lock(
        self,
        *,
        request: ConnectorActionRequestDAO,
        action_spec: ConnectorActionSpecDAO,
        decision: AuditDecision,
        initial_authorization: EvaluatedAuthorizationDAO,
        action_context: ConnectorExecutionContextDAO,
        prepared_action: Optional[PreparedActionDAO],
    ) -> AuthorizationSnapshotFactsDAO:
        """Linearize dispatch admission under lifecycle SH and audit every refused or interrupted admission.

        Args:
            request (ConnectorActionRequestDAO): Call being admitted.
            action_spec (ConnectorActionSpecDAO): Cached action declaration from Stage A.
            decision (AuditDecision): Stage A decision recorded on admission failures.
            initial_authorization (EvaluatedAuthorizationDAO): Authorization the call was admitted under.
            action_context (ConnectorExecutionContextDAO): Credential generation loaded for dispatch.
            prepared_action (Optional[PreparedActionDAO]): Frozen plan for prepared dispatch, if any.

        Returns:
            AuthorizationSnapshotFactsDAO: Committed facts current at the admission boundary.

        Raises:
            ConnectorStaleAuthorizationError: Authorization, credential generation or plan integrity changed.
            ConnectorError: Lock acquisition or fact loading failed.
            asyncio.CancelledError: Admission was cancelled before dispatch.
        """
        try:
            async with self._lock_manager.lifecycle_lock(
                connection_id=action_context.connection.connection_id, exclusive=False
            ):
                return await self._revalidate_dispatch_admission(
                    request=request,
                    initial_authorization=initial_authorization,
                    action_context=action_context,
                    prepared_action=prepared_action,
                )
        except asyncio.CancelledError:
            await self._record_action_audit(
                request=request,
                connection_id=action_context.connection.connection_id,
                action_class=action_spec.action_class,
                decision="cancelled",
                outcome=AuditOutcome.CANCELLED,
                summary_redacted="action_admission_cancelled",
            )
            raise
        except ConnectorStaleAuthorizationError as error:
            await self._record_action_audit(
                request=request,
                connection_id=action_context.connection.connection_id,
                action_class=action_spec.action_class,
                decision="denied_stale",
                outcome=AuditOutcome.BLOCKED,
                summary_redacted=error.error_code or "authorization_changed_before_dispatch",
            )
            raise
        except ConnectorError as error:
            await self._record_action_audit(
                request=request,
                connection_id=action_context.connection.connection_id,
                action_class=action_spec.action_class,
                decision=decision,
                outcome=AuditOutcome.FAILED,
                summary_redacted=error.error_code or type(error).__name__,
            )
            raise

    async def _revalidate_dispatch_admission(
        self,
        *,
        request: ConnectorActionRequestDAO,
        initial_authorization: EvaluatedAuthorizationDAO,
        action_context: ConnectorExecutionContextDAO,
        prepared_action: Optional[PreparedActionDAO],
    ) -> AuthorizationSnapshotFactsDAO:
        """Re-read committed facts and require unchanged authorization, credential and plan."""
        current_facts: Optional[AuthorizationSnapshotFactsDAO] = (
            await self._repository.find_authorization_snapshot(
                connector_id=request.connector_id, action_id=request.action_id
            )
        )
        if current_facts is None:
            raise ConnectorStaleAuthorizationError("authorization_changed_before_dispatch")
        current_authorization: EvaluatedAuthorizationDAO = ConnectorPermissionEvaluator.evaluate(
            facts=current_facts
        )
        self._ensure_authorization_unchanged(
            initial_fingerprint=initial_authorization.snapshot.authorization_fingerprint,
            current_authorization=current_authorization,
        )
        if action_context.credential.credential_version != current_authorization.snapshot.credential_version:
            raise ConnectorStaleAuthorizationError("credential_changed_before_dispatch")
        if prepared_action is not None:
            prepared_action.verify_integrity()
            if (
                prepared_action.authorization_fingerprint
                != current_authorization.snapshot.authorization_fingerprint
            ):
                raise ConnectorStaleAuthorizationError("prepared_authorization_changed")
        return current_facts

    @staticmethod
    def _post_dispatch_error_outcome(
        *, error: ConnectorError, action_class: ConnectorActionClass
    ) -> AuditOutcome:
        """Classify dispatch failure using adapter-declared effect evidence, never ID novelty.

        Args:
            error (ConnectorError): Typed failure from the admitted adapter.
            action_class (ConnectorActionClass): Declared action class.

        Returns:
            AuditOutcome: Unknown effect, confirmed partial mutation, or definite failure.
        """
        if isinstance(error, ConnectorUncertainWriteError):
            return AuditOutcome.UNCERTAIN
        if action_class is ConnectorActionClass.MUTATING and isinstance(
            error, ConnectorReauthRequiredAfterPartialWriteError
        ):
            return AuditOutcome.PARTIAL
        return AuditOutcome.FAILED

    async def _mark_admitted_connection_reauth_required(
        self, *, action_context: ConnectorExecutionContextDAO, error_code: str
    ) -> None:
        """Move the admitted shared connection to ``reauth_required`` without masking the primary error.

        The foundation refresher owns the CAS on the exact admitted generation, so a connection already
        changed by reconnect, refresh, disconnect or a concurrent 401 is never overwritten or resurrected.
        Transition persistence failures are swallowed because the caller re-raises the provider's 401.
        """
        try:
            await self._refresher.mark_reauthentication_required(
                connection_id=action_context.connection.connection_id,
                security_version=action_context.connection.security_version,
                credential_version=action_context.credential.credential_version,
                error_code=error_code,
            )
        except Exception:
            return

    @staticmethod
    def _merge_execution_reconciliation_ids(
        *, execution_context: ConnectorExecutionContextDAO, observed_ids: object
    ) -> dict[str, str]:
        """Combine shared adapter recovery handles with handles attached to its outcome."""
        reconciliation_ids: dict[str, str] = dict(execution_context.reconciliation_ids)
        if isinstance(observed_ids, Mapping):
            reconciliation_ids.update(
                {
                    recovery_key: recovery_value
                    for recovery_key, recovery_value in observed_ids.items()
                    if isinstance(recovery_key, str) and isinstance(recovery_value, str)
                }
            )
        return reconciliation_ids

    @staticmethod
    def _ensure_approval_matches(
        *,
        approval_result: ApprovalResultDAO,
        request: ConnectorActionRequestDAO,
        prepared_action: PreparedActionDAO,
        confirmation_id: str,
    ) -> None:
        """Require approval to match its fresh confirmation, call, payload and authorization."""
        approval_matches: bool = (
            approval_result.confirmation_id == confirmation_id
            and approval_result.approved
            and approval_result.tool_call_id == request.tool_call_id
            and approval_result.payload_sha256 == prepared_action.payload_sha256
            and approval_result.authorization_fingerprint == prepared_action.authorization_fingerprint
        )
        if approval_matches:
            return
        raise ConnectorConfirmationDeniedError("confirmation_denied_or_mismatched")

    @staticmethod
    def _ensure_authorization_unchanged(
        *, initial_fingerprint: str, current_authorization: EvaluatedAuthorizationDAO
    ) -> None:
        """Reject action admission when authorization facts or policy have changed."""
        if (
            current_authorization.snapshot.authorization_fingerprint != initial_fingerprint
            or current_authorization.decision.outcome not in {"allowed", "confirm_required"}
        ):
            raise ConnectorStaleAuthorizationError("authorization_changed_before_dispatch")

    def _redact_action_result(
        self, *, action_result: ConnectorActionResultDAO, redactor: SecretRedactor
    ) -> ConnectorActionResultDAO:
        """Scrub every model-visible provider result field before ToolMessage conversion."""
        redacted_data: dict[str, object] = cast(
            dict[str, object], redactor.redact_payload(payload=action_result.data)
        )
        redacted_reconciliation_ids: dict[str, str] = cast(
            dict[str, str], redactor.redact_payload(payload=action_result.reconciliation_ids)
        )
        redacted_warnings: tuple[str, ...] = cast(
            tuple[str, ...], redactor.redact_payload(payload=action_result.warnings)
        )
        return action_result.model_copy(
            update={
                "summary": redactor.redact_text(text=action_result.summary),
                "data": redacted_data,
                "reconciliation_ids": redacted_reconciliation_ids,
                "warnings": redacted_warnings,
            }
        )

    async def _record_action_audit_if_database_exists(
        self,
        *,
        request: ConnectorActionRequestDAO,
        action_class: ConnectorActionClass,
        decision: AuditDecision,
        outcome: AuditOutcome,
        summary_redacted: str,
    ) -> bool:
        """Audit a pre-database rejection only when connector persistence already exists."""
        if not self._repository.db_path.exists():
            return False
        await self._open_repository()
        return await self._record_action_audit(
            request=request,
            connection_id=None,
            action_class=action_class,
            decision=decision,
            outcome=outcome,
            summary_redacted=summary_redacted,
        )

    @staticmethod
    def _audit_summary_with_reconciliation_ids(*, summary: str, reconciliation_ids: dict[str, str]) -> str:
        """Retain known provider handles in the bounded audit summary for uncertain writes."""
        if not reconciliation_ids:
            return summary[:512]
        serialized_ids: str = canonical_json_bytes(value=reconciliation_ids).decode("utf-8")
        return f"{summary} reconciliation_ids={serialized_ids}"[:512]

    async def _record_action_audit(
        self,
        *,
        request: ConnectorActionRequestDAO,
        connection_id: Optional[str],
        action_class: ConnectorActionClass,
        decision: AuditDecision,
        outcome: AuditOutcome,
        summary_redacted: str,
    ) -> bool:
        """Persist one bounded redacted outcome without masking the action's primary result."""
        try:
            await self._repository.record_audit(
                entry=ActionAuditEntryDAO(
                    audit_id=str(uuid4()),
                    connector_id=request.connector_id,
                    connection_id=connection_id,
                    action_id=request.action_id,
                    action_class=action_class,
                    decision=decision,
                    outcome=outcome,
                    summary_redacted=summary_redacted[:512],
                    created_at=self._clock(),
                )
            )
            return True
        except Exception:
            return False

    async def close(self) -> None:
        """Close warm adapters before draining and closing their shared SQLite repository.

        WHO: CLI/TUI owners call this at process exit or owned modal unmount.
        WHEN: Once after service operations stop admitting new work.
        LIFETIME: Retires all cached adapter resources before repository worker shutdown.

        Raises:
            asyncio.CancelledError: Cancellation is re-raised after adapter and repository cleanup settle.
            Exception: An adapter close can fail after the repository is still safely closed.
        """
        if self._closed:
            return
        self._closed = True
        adapter_close_errors: list[BaseException] = []
        for adapter in tuple(self._warm_adapters_by_connection_id.values()):
            try:
                await self._close_adapter_before_wipe(adapter=adapter)
            except BaseException as error:
                adapter_close_errors.append(error)
        repository_close_error: Optional[BaseException] = None
        try:
            await self._repository.close()
        except BaseException as error:
            repository_close_error = error
        if isinstance(repository_close_error, asyncio.CancelledError):
            raise repository_close_error
        if repository_close_error is not None:
            raise repository_close_error
        if adapter_close_errors:
            raise adapter_close_errors[0]

    async def _resolve_connector_for_connect(
        self, *, request: ConnectRequestDAO
    ) -> tuple[ConnectorDescriptorDAO, Optional[ConnectorAdapter], Optional[str]]:
        """Resolve eligibility facts before constructing any permitted adapter."""
        try:
            descriptor: ConnectorDescriptorDAO = self._registry.get_builtin_descriptor(
                connector_id=request.connector_id
            )
        except UnknownConnectorError:
            adapter_reference: Optional[str] = request.adapter_reference
            if adapter_reference is None:
                adapter_reference = self._repository.find_adapter_ref_sync(connector_id=request.connector_id)
            if adapter_reference is None:
                raise UnknownConnectorError("unknown_connector")
            adapter: ConnectorAdapter = self._resolve_adapter(
                connector_id=request.connector_id,
                adapter_ref=adapter_reference,
                config=request.config
                or self._repository.find_binding_config_sync(connector_id=request.connector_id),
            )
            return adapter.descriptor(), adapter, adapter_reference
        if descriptor.blocked_decision_id is not None:
            return descriptor, None, request.adapter_reference
        adapter_reference = request.adapter_reference
        adapter = self._registry.resolve(connector_id=request.connector_id, adapter_ref=adapter_reference)
        return descriptor, adapter, adapter_reference

    def _ensure_auth_method_supported(
        self, *, descriptor: ConnectorDescriptorDAO, auth_method: Optional[ConnectorAuthMethod]
    ) -> None:
        """Reject an explicitly requested auth method not declared by the adapter."""
        if auth_method is not None and auth_method not in descriptor.supported_auth_methods:
            raise ConnectorConfigError("unsupported_auth_method")

    async def _open_repository(self) -> None:
        """Open the lazy repository before the first persisted lifecycle operation."""
        await self._repository.open()

    async def _capture_connect_baseline_or_reuse(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        adapter_reference: Optional[str],
    ) -> ConnectBaselineDAO | ConnectionStatusDAO:
        """Capture provider generation under lock or return a compatible binding reuse."""
        async with self._lock_manager.provider_lock(provider_key=descriptor.provider_key):
            if descriptor.uses_local_session_dir:
                await self._reconcile_orphan_session_journals(provider_key=descriptor.provider_key)
            existing_connection, existing_bindings = await self._repository.find_by_provider_with_bindings(
                provider_key=descriptor.provider_key
            )
            existing_binding_for_self: Optional[ConnectorBindingDAO] = next(
                (binding for binding in existing_bindings if binding.connector_id == request.connector_id),
                None,
            )
            sibling_bindings: tuple[ConnectorBindingDAO, ...] = tuple(
                binding for binding in existing_bindings if binding.connector_id != request.connector_id
            )
            if existing_connection is not None and sibling_bindings:
                self._ensure_sibling_auth_method(
                    request_auth_method=request.auth_method,
                    existing_auth_method=existing_connection.auth_method,
                )
            requested_scopes: tuple[str, ...] = tuple(
                sorted(set(request.requested_scopes or descriptor.default_scopes))
            )
            if existing_connection is not None and self._is_compatible_connection_reuse(
                request=request,
                existing_connection=existing_connection,
                requested_scopes=requested_scopes,
            ):
                reused_status: Optional[ConnectionStatusDAO] = await self._reuse_compatible_connection(
                    request=request,
                    descriptor=descriptor,
                    adapter_reference=adapter_reference,
                    existing_connection=existing_connection,
                    existing_binding_for_self=existing_binding_for_self,
                )
                if reused_status is not None:
                    return reused_status
            pre_wait_credential: Optional[ProviderCredentialDAO] = (
                await self._repository.find_credential(connection_id=existing_connection.connection_id)
                if existing_connection is not None
                else None
            )
            union_scopes: tuple[str, ...] = self._build_union_scopes(
                existing_connection=existing_connection,
                requested_scopes=requested_scopes,
                force_reauth=request.force_reauth,
            )
            return ConnectBaselineDAO(
                expected_connection_id=(existing_connection.connection_id if existing_connection else None),
                expected_security_version=(
                    existing_connection.security_version if existing_connection else None
                ),
                expected_credential_version=(
                    existing_connection.credential_version if existing_connection else None
                ),
                expected_account_label=(existing_connection.account_label if existing_connection else None),
                expected_account_subject=(
                    existing_connection.account_subject if existing_connection else None
                ),
                expected_auth_method=(existing_connection.auth_method if existing_connection else None),
                target_connection_id=(
                    existing_connection.connection_id if existing_connection else str(uuid4())
                ),
                requested_scopes=requested_scopes,
                union_scopes=union_scopes,
                pre_wait_credential=pre_wait_credential,
                staging_dir_name=f".staging-{uuid4()}" if descriptor.uses_local_session_dir else None,
            )

    @staticmethod
    def _ensure_sibling_auth_method(
        *, request_auth_method: Optional[ConnectorAuthMethod], existing_auth_method: ConnectorAuthMethod
    ) -> None:
        """Keep active sibling bindings on their provider's existing auth method."""
        if request_auth_method not in (None, existing_auth_method):
            raise ConnectorModeMismatchError("provider_auth_method_mismatch")

    @staticmethod
    def _is_compatible_connection_reuse(
        *,
        request: ConnectRequestDAO,
        existing_connection: Optional[ProviderConnectionDAO],
        requested_scopes: tuple[str, ...],
    ) -> bool:
        """Return whether connected state already covers this request without reauthentication."""
        if existing_connection is None or existing_connection.status is not ConnectorStatus.CONNECTED:
            return False
        if request.force_reauth or request.auth_method not in (None, existing_connection.auth_method):
            return False
        return existing_connection.auth_method.is_scope_exempt or set(requested_scopes).issubset(
            existing_connection.granted_scopes
        )

    async def _reuse_compatible_connection(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        adapter_reference: Optional[str],
        existing_connection: ProviderConnectionDAO,
        existing_binding_for_self: Optional[ConnectorBindingDAO],
    ) -> Optional[ConnectionStatusDAO]:
        """Recheck one connected generation then atomically refresh its connector binding.

        Returns ``None`` so the caller runs fresh authentication and discovery whenever reuse cannot
        name the binding's actions without provider I/O (see ``_select_reuse_binding_contract``).
        """
        persisted_adapter_reference: Optional[str] = self._select_binding_adapter_ref(
            request_adapter_reference=adapter_reference,
            existing_binding=existing_binding_for_self,
        )
        reuse_contract: Optional[tuple[dict[str, object], tuple[ConnectorActionSpecDAO, ...]]] = (
            self._select_reuse_binding_contract(
                request=request,
                adapter_reference=persisted_adapter_reference,
                existing_binding_for_self=existing_binding_for_self,
            )
        )
        if reuse_contract is None:
            return None
        reused_config, reused_actions = reuse_contract
        async with self._lock_manager.lifecycle_lock(
            connection_id=existing_connection.connection_id, exclusive=True
        ):
            current_connection, current_credential = (
                await self._repository.find_connection_and_credential_atomic(
                    connection_id=existing_connection.connection_id
                )
            )
            if current_connection is None or current_credential is None:
                return None
            if (
                current_connection.security_version != existing_connection.security_version
                or current_connection.credential_version != existing_connection.credential_version
            ):
                return None
            redactor: SecretRedactor = SecretRedactor(credentials=[current_credential])
            binding: ConnectorBindingDAO = ConnectorBindingDAO(
                connector_id=request.connector_id,
                connection_id=current_connection.connection_id,
                transport_mode=descriptor.default_transport_mode,
                adapter_ref=persisted_adapter_reference,
                config=reused_config,
                cached_actions=tuple(
                    ConnectorActionSpecDAO.model_validate(
                        redactor.redact_payload(payload=action.model_dump(mode="python"))
                    )
                    for action in reused_actions
                ),
                security_version=(
                    (existing_binding_for_self.security_version + 1) if existing_binding_for_self else 1
                ),
                created_at=(
                    existing_binding_for_self.created_at if existing_binding_for_self else self._clock()
                ),
                updated_at=self._clock(),
            )
            return await self._repository.upsert_binding_only(
                binding=binding,
                expected_connection_security_version=current_connection.security_version,
            )

    def _select_reuse_binding_contract(
        self,
        *,
        request: ConnectRequestDAO,
        adapter_reference: Optional[str],
        existing_binding_for_self: Optional[ConnectorBindingDAO],
    ) -> Optional[tuple[dict[str, object], tuple[ConnectorActionSpecDAO, ...]]]:
        """Choose the config and action catalog a no-I/O binding reuse may publish, or require fresh auth.

        Static adapters declare their catalog, so reuse republishes ``adapter.actions()`` with the
        requested config. A discovering adapter (generic MCP) declares nothing until it talks to its
        server: reuse is valid only for the same binding with canonically identical config, and then
        keeps the binding's validated cached actions. Any other discovering request (no binding yet,
        or a changed server, auth or mapping config) returns ``None`` so connect runs authentication
        plus discovery instead of publishing an empty catalog or an undiscovered server URL.

        Args:
            request (ConnectRequestDAO): Connect request whose config is compared with the binding's.
            adapter_reference (Optional[str]): Adapter reference the binding will persist.
            existing_binding_for_self (Optional[ConnectorBindingDAO]): This connector's current binding.

        Returns:
            Optional[tuple[dict[str, object], tuple[ConnectorActionSpecDAO, ...]]]: Config and actions to
                republish, or ``None`` when reuse would be unsafe.
        """
        adapter: ConnectorAdapter = self._resolve_adapter(
            connector_id=request.connector_id, adapter_ref=adapter_reference, config=request.config
        )
        if not isinstance(adapter, ActionDiscoveringAdapter):
            return request.config, adapter.actions()
        if existing_binding_for_self is None or not existing_binding_for_self.cached_actions:
            return None
        if canonical_json_bytes(value=request.config) != canonical_json_bytes(
            value=existing_binding_for_self.config
        ):
            return None
        return existing_binding_for_self.config, existing_binding_for_self.cached_actions

    @staticmethod
    def _select_binding_adapter_ref(
        *, request_adapter_reference: Optional[str], existing_binding: Optional[ConnectorBindingDAO]
    ) -> Optional[str]:
        """Preserve omitted adapter references and reject conflicting explicit values."""
        existing_adapter_reference: Optional[str] = (
            existing_binding.adapter_ref if existing_binding is not None else None
        )
        if (
            request_adapter_reference is not None
            and existing_adapter_reference is not None
            and request_adapter_reference != existing_adapter_reference
        ):
            raise ConnectorConfigError("adapter_reference_mismatch")
        return request_adapter_reference or existing_adapter_reference

    @staticmethod
    def _build_union_scopes(
        *,
        existing_connection: Optional[ProviderConnectionDAO],
        requested_scopes: tuple[str, ...],
        force_reauth: bool,
    ) -> tuple[str, ...]:
        """Request cumulative Google grants even when forcing a fresh consent exchange.

        Other providers retain the foundation's explicit forced-scope replacement.
        Requested scopes never imply that the provider actually granted them.
        """
        if (
            existing_connection is None
            or existing_connection.status is not ConnectorStatus.CONNECTED
            or (force_reauth and existing_connection.provider_key != "google")
        ):
            return requested_scopes
        return tuple(sorted(set(existing_connection.granted_scopes).union(requested_scopes)))

    def _create_staging_session_dir(
        self, *, descriptor: ConnectorDescriptorDAO, baseline: ConnectBaselineDAO
    ) -> Optional[Path]:
        """Create a private session staging directory only for native-session adapters."""
        if not descriptor.uses_local_session_dir:
            return None
        sessions_root: Path = self._create_private_sessions_root_for_provider(
            provider_key=descriptor.provider_key
        )
        if baseline.staging_dir_name is None:
            raise ConnectorConfigError("staging_session_dir_missing")
        staging_path: Path = sessions_root / baseline.staging_dir_name
        staging_path.mkdir(mode=0o700)
        if staging_path.is_symlink() or not staging_path.is_dir():
            raise ConnectorSecurityError("session_path_outside_root")
        os.chmod(staging_path, mode=0o700, follow_symlinks=False)
        return staging_path

    async def _authenticate_with_operation_redactor(
        self,
        *,
        adapter: ConnectorAdapter,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        baseline: ConnectBaselineDAO,
        staging_session_dir: Optional[Path],
        callbacks: AuthCallbacksProtocol,
    ) -> AuthResultDAO:
        """Run adapter authentication while stored and provisional values are scrubbed."""
        redactor: SecretRedactor = SecretRedactor(
            credentials=[baseline.pre_wait_credential] if baseline.pre_wait_credential else ()
        )
        auth_request: AdapterAuthRequestDAO = AdapterAuthRequestDAO(
            connector_id=request.connector_id,
            provider_key=descriptor.provider_key,
            target_connection_id=baseline.target_connection_id,
            auth_method=request.auth_method,
            requested_scopes=baseline.union_scopes,
            existing_connection_id=baseline.expected_connection_id,
            existing_credential=baseline.pre_wait_credential,
            expected_account_subject=baseline.expected_account_subject,
            expected_account_label=baseline.expected_account_label,
            force_reauth=request.force_reauth,
            acknowledged_risk=request.acknowledged_risk,
            staging_session_dir=baseline.staging_dir_name,
            config=request.config,
        )
        try:
            with redactor.activate():
                auth_result: AuthResultDAO = await adapter.authenticate(
                    request=auth_request, callbacks=callbacks
                )
        except asyncio.CancelledError:
            raise
        except ConnectorError as error:
            raise self._redact_connector_error(error=error, redactor=redactor) from None
        self._ensure_auth_result_supported(descriptor=descriptor, auth_result=auth_result)
        ensure_connector_config_free_of_secrets(config=auth_result.config)
        return auth_result

    @staticmethod
    def _ensure_auth_result_supported(
        *, descriptor: ConnectorDescriptorDAO, auth_result: AuthResultDAO
    ) -> None:
        """Reject adapter results whose auth method is outside descriptor capabilities."""
        if auth_result.auth_method not in descriptor.supported_auth_methods:
            raise ConnectorConfigError("unsupported_auth_method")

    def _delete_staging_session_dir_if_native_close_confirmed(
        self,
        *,
        descriptor: ConnectorDescriptorDAO,
        staging_session_dir: Optional[Path],
        error: BaseException,
    ) -> None:
        """Delete only owned staging state whose native client is confirmed closed."""
        if not descriptor.uses_local_session_dir or staging_session_dir is None:
            return
        if isinstance(error, asyncio.CancelledError) and not getattr(error, "native_close_confirmed", False):
            return
        if not getattr(error, "native_close_confirmed", True):
            return
        try:
            provider_sessions_root: Path = staging_session_dir.parent
            self._ensure_path_inside_sessions_root(
                provider_sessions_root=provider_sessions_root,
                session_directory=staging_session_dir,
            )
            shutil.rmtree(staging_session_dir, ignore_errors=True)
        except (ConnectorSecurityError, OSError):
            return

    async def _promote_local_session_with_journal(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        adapter_reference: Optional[str],
        auth_result: AuthResultDAO,
        baseline: ConnectBaselineDAO,
        staging_session_dir: Optional[Path],
    ) -> ConnectionStatusDAO:
        """Commit native session files and their credential under ordered cross-process locks.

        WHO: ``connect`` delegates here after successful native authentication.
        WHEN: Before a native session becomes visible as the provider's live session.
        DATA FLOW: Staging, journal, optional rollback, and one SQLite generation form a recoverable pair.
        """
        if staging_session_dir is None or baseline.staging_dir_name is None:
            raise ConnectorConfigError("staging_session_dir_missing")
        try:
            async with self._lock_manager.provider_lock(provider_key=descriptor.provider_key):
                await self._reconcile_orphan_session_journals(provider_key=descriptor.provider_key)
                current_connection, _current_credential, current_bindings = (
                    await self._repository.find_by_provider_full(provider_key=descriptor.provider_key)
                )
                if baseline.expected_connection_id is None and current_connection is not None:
                    await self._ensure_connection_generation_unchanged(
                        baseline=baseline,
                        request=request,
                        descriptor=descriptor,
                        auth_result=auth_result,
                        current_connection=current_connection,
                        current_credential=_current_credential,
                        current_bindings=current_bindings,
                    )
                    self._delete_staging_session_dir_if_native_close_confirmed(
                        descriptor=descriptor,
                        staging_session_dir=staging_session_dir,
                        error=RuntimeError("concurrent first connection adopted"),
                    )
                    return await self._adopt_concurrent_first_connection(
                        request=request,
                        descriptor=descriptor,
                        adapter_reference=adapter_reference,
                        auth_result=auth_result,
                        current_connection=current_connection,
                        current_bindings=current_bindings,
                    )
                async with self._lock_manager.lifecycle_lock(
                    connection_id=baseline.target_connection_id, exclusive=True
                ):
                    async with self._lock_manager.session_lease(connection_id=baseline.target_connection_id):
                        await self._reconcile_session_journal_locked(
                            connection_id=baseline.target_connection_id,
                            provider_key=descriptor.provider_key,
                        )
                        return await self._promote_session_with_locks(
                            request=request,
                            descriptor=descriptor,
                            adapter_reference=adapter_reference,
                            auth_result=auth_result,
                            baseline=baseline,
                            staging_session_dir=staging_session_dir,
                        )
        except BaseException as error:
            self._delete_staging_session_dir_if_native_close_confirmed(
                descriptor=descriptor,
                staging_session_dir=staging_session_dir,
                error=error,
            )
            raise

    async def _promote_session_with_locks(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        adapter_reference: Optional[str],
        auth_result: AuthResultDAO,
        baseline: ConnectBaselineDAO,
        staging_session_dir: Path,
    ) -> ConnectionStatusDAO:
        """Validate the current provider generation, journal file promotion, and commit SQLite."""
        current_connection, current_credential, current_bindings = (
            await self._repository.find_by_provider_full(provider_key=descriptor.provider_key)
        )
        await self._ensure_connection_generation_unchanged(
            baseline=baseline,
            request=request,
            descriptor=descriptor,
            auth_result=auth_result,
            current_connection=current_connection,
            current_credential=current_credential,
            current_bindings=current_bindings,
        )
        connection, credential, binding = self._build_authenticated_connection_records(
            request=request,
            descriptor=descriptor,
            adapter_reference=adapter_reference,
            auth_result=auth_result,
            baseline=baseline,
            current_connection=current_connection,
            current_credential=current_credential,
            current_bindings=current_bindings,
        )
        journal: SessionPromotionJournalDAO = self._build_session_promotion_journal(
            descriptor=descriptor,
            baseline=baseline,
            connection=connection,
        )
        self._write_session_promotion_journal(journal=journal)
        try:
            self._swap_staging_into_live_session_dir(journal=journal)
            connection_status: ConnectionStatusDAO = await self._repository.commit_connection_atomic(
                connection=connection,
                credential=credential,
                binding=binding,
                expected_connection_id=baseline.expected_connection_id,
                expected_security_version=baseline.expected_security_version,
                expected_credential_version=baseline.expected_credential_version,
            )
        except asyncio.CancelledError:
            await self._settle_session_promotion_after_cancel(journal=journal)
            raise
        except BaseException:
            self._roll_back_uncommitted_session_promotion(journal=journal)
            raise
        await self._finish_committed_session_promotion(journal=journal)
        return connection_status

    def _build_session_promotion_journal(
        self,
        *,
        descriptor: ConnectorDescriptorDAO,
        baseline: ConnectBaselineDAO,
        connection: ProviderConnectionDAO,
    ) -> SessionPromotionJournalDAO:
        """Describe fresh or reconnect directory promotion using relative private names."""
        sessions_root: Path = self._create_private_sessions_root_for_provider(
            provider_key=descriptor.provider_key
        )
        live_session_dir: Path = sessions_root / baseline.target_connection_id
        reconnect: bool = os.path.lexists(live_session_dir)
        rollback_dir_name: Optional[str] = f".rollback-{uuid4()}" if reconnect else None
        journal: SessionPromotionJournalDAO = SessionPromotionJournalDAO(
            connection_id=baseline.target_connection_id,
            provider_key=descriptor.provider_key,
            target_credential_version=connection.credential_version,
            mode="reconnect" if reconnect else "fresh",
            staging_dir=baseline.staging_dir_name or "",
            rollback_dir=rollback_dir_name,
            created_at=self._clock(),
        )
        self._ensure_session_journal_paths_safe(journal=journal)
        return journal

    def _create_private_sessions_root_for_provider(self, *, provider_key: str) -> Path:
        """Create private provider session directories and reject existing symlink components."""
        connectors_dir: Path = self._repository.connectors_dir
        sessions_dir: Path = connectors_dir / "sessions"
        provider_sessions_root: Path = sessions_dir / provider_key
        for directory_path in (connectors_dir, sessions_dir, provider_sessions_root):
            if directory_path.is_symlink():
                raise ConnectorSecurityError("session_path_outside_root")
            try:
                directory_path.mkdir(mode=0o700)
            except FileExistsError:
                pass
            if not directory_path.is_dir() or directory_path.is_symlink():
                raise ConnectorSecurityError("session_path_outside_root")
            os.chmod(directory_path, mode=0o700, follow_symlinks=False)
        return provider_sessions_root

    def _ensure_session_journal_paths_safe(self, *, journal: SessionPromotionJournalDAO) -> None:
        """Reject symlinked or escaping live, staging, rollback and journal paths before mutation."""
        connectors_dir: Path = self._repository.connectors_dir
        sessions_dir: Path = connectors_dir / "sessions"
        sessions_root: Path = sessions_dir / journal.provider_key
        if any(path.is_symlink() for path in (connectors_dir, sessions_dir, sessions_root)):
            raise ConnectorSecurityError("session_path_outside_root")
        if not sessions_root.is_dir():
            raise ConnectorSecurityError("session_path_outside_root")
        resolved_root: Path = sessions_root.resolve(strict=True)
        relative_names: tuple[str, ...] = tuple(
            name
            for name in (
                journal.connection_id,
                journal.staging_dir,
                journal.rollback_dir,
                f"{journal.connection_id}.journal.json",
            )
            if name is not None
        )
        for relative_name in relative_names:
            session_path: Path = sessions_root / relative_name
            if session_path.is_symlink():
                raise ConnectorSecurityError("session_path_outside_root")
            resolved_path: Path = session_path.resolve(strict=False)
            if not resolved_path.is_relative_to(resolved_root) or resolved_path == resolved_root:
                raise ConnectorSecurityError("session_path_outside_root")
            if os.path.lexists(session_path) and not session_path.is_dir():
                if relative_name.endswith(".journal.json"):
                    continue
                raise ConnectorSecurityError("session_path_outside_root")

    def _write_session_promotion_journal(self, *, journal: SessionPromotionJournalDAO) -> None:
        """Persist a validated journal with private file mode and parent-directory durability."""
        self._ensure_session_journal_paths_safe(journal=journal)
        sessions_root: Path = self._repository.connectors_dir / "sessions" / journal.provider_key
        journal_path: Path = sessions_root / f"{journal.connection_id}.journal.json"
        temporary_path: Path = sessions_root / f".{journal.connection_id}.{uuid4()}.tmp"
        journal_bytes: bytes = json.dumps(
            journal.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        file_descriptor: int = os.open(
            path=str(temporary_path),
            flags=os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            mode=0o600,
        )
        try:
            os.fchmod(file_descriptor, 0o600)
            with os.fdopen(file_descriptor, "wb") as journal_file:
                journal_file.write(journal_bytes)
                journal_file.flush()
                os.fsync(journal_file.fileno())
            os.replace(temporary_path, journal_path)
            self._fsync_directory(path=sessions_root)
        except BaseException:
            with suppress(FileNotFoundError):
                temporary_path.unlink()
            raise

    def _swap_staging_into_live_session_dir(self, *, journal: SessionPromotionJournalDAO) -> None:
        """Rename the old live session to rollback and staging to live, then sync the parent."""
        sessions_root: Path = self._repository.connectors_dir / "sessions" / journal.provider_key
        live_session_dir: Path = sessions_root / journal.connection_id
        staging_session_dir: Path = sessions_root / journal.staging_dir
        if journal.rollback_dir is not None:
            os.replace(live_session_dir, sessions_root / journal.rollback_dir)
        os.replace(staging_session_dir, live_session_dir)
        self._fsync_directory(path=sessions_root)

    async def _finish_committed_session_promotion(self, *, journal: SessionPromotionJournalDAO) -> None:
        """Checkpoint SQLite, remove rollback, and retain the journal while rollback remains."""
        was_cancelled: bool = False
        try:
            await self._repository.checkpoint_wal_full()
        except asyncio.CancelledError:
            was_cancelled = True
            await self._repository.checkpoint_wal_full()
        sessions_root: Path = self._repository.connectors_dir / "sessions" / journal.provider_key
        if journal.rollback_dir is not None:
            rollback_session_dir: Path = sessions_root / journal.rollback_dir
            try:
                self._delete_session_directory_if_present(session_directory=rollback_session_dir)
                self._fsync_directory(path=sessions_root)
            except OSError:
                if was_cancelled:
                    raise asyncio.CancelledError
                return
        journal_path: Path = sessions_root / f"{journal.connection_id}.journal.json"
        self._delete_session_file_if_present(session_file=journal_path)
        self._fsync_directory(path=sessions_root)
        if was_cancelled:
            raise asyncio.CancelledError

    def _roll_back_uncommitted_session_promotion(self, *, journal: SessionPromotionJournalDAO) -> None:
        """Restore a reconnect rollback or remove a fresh uncommitted live session."""
        self._ensure_session_journal_paths_safe(journal=journal)
        sessions_root: Path = self._repository.connectors_dir / "sessions" / journal.provider_key
        live_session_dir: Path = sessions_root / journal.connection_id
        staging_session_dir: Path = sessions_root / journal.staging_dir
        rollback_session_dir: Optional[Path] = (
            sessions_root / journal.rollback_dir if journal.rollback_dir is not None else None
        )
        if rollback_session_dir is not None and os.path.lexists(rollback_session_dir):
            self._delete_session_directory_if_present(session_directory=live_session_dir)
            os.replace(rollback_session_dir, live_session_dir)
        elif journal.mode == "fresh":
            self._delete_session_directory_if_present(session_directory=live_session_dir)
        self._delete_session_directory_if_present(session_directory=staging_session_dir)
        self._fsync_directory(path=sessions_root)
        self._delete_session_file_if_present(
            session_file=sessions_root / f"{journal.connection_id}.journal.json"
        )
        self._fsync_directory(path=sessions_root)

    async def _settle_session_promotion_after_cancel(self, *, journal: SessionPromotionJournalDAO) -> None:
        """Choose forward completion or rollback only after the submitted commit worker settles."""
        is_committed: bool = await self._is_session_promotion_committed(journal=journal)
        if is_committed:
            await self._finish_committed_session_promotion(journal=journal)
            return
        self._roll_back_uncommitted_session_promotion(journal=journal)

    async def _is_session_promotion_committed(self, *, journal: SessionPromotionJournalDAO) -> bool:
        """Read settled SQLite state to choose forward cleanup after commit cancellation."""
        connection, credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=journal.connection_id
        )
        return (
            connection is not None
            and credential is not None
            and credential.credential_version >= journal.target_credential_version
        )

    async def reconcile_session_journal(self, *, connection_id: str, provider_key: str) -> None:
        """Reconcile one durable session journal while holding lifecycle then session locks.

        WHO: Connectors and explicit recovery callers use this before trusting native-session files.
        WHEN: Before a target session promotion or after a process restart discovers journal state.
        """
        self._ensure_session_journal_identity(connection_id=connection_id, provider_key=provider_key)
        sessions_root: Path = self._repository.connectors_dir / "sessions" / provider_key
        journal_path: Path = sessions_root / f"{connection_id}.journal.json"
        if not os.path.lexists(journal_path):
            return
        self._ensure_session_journal_parent_paths_safe(provider_key=provider_key)
        self._read_session_promotion_journal(
            journal_path=journal_path,
            connection_id=connection_id,
            provider_key=provider_key,
        )
        async with self._lock_manager.lifecycle_lock(connection_id=connection_id, exclusive=True):
            async with self._lock_manager.session_lease(connection_id=connection_id):
                await self._open_repository()
                await self._reconcile_session_journal_locked(
                    connection_id=connection_id, provider_key=provider_key
                )

    async def _reconcile_session_journal_locked(self, *, connection_id: str, provider_key: str) -> None:
        """Validate and reconcile one journal after lifecycle EX and session EX are held."""
        sessions_root: Path = self._repository.connectors_dir / "sessions" / provider_key
        journal_path: Path = sessions_root / f"{connection_id}.journal.json"
        if not os.path.lexists(journal_path):
            return
        self._ensure_session_journal_parent_paths_safe(provider_key=provider_key)
        journal: SessionPromotionJournalDAO = self._read_session_promotion_journal(
            journal_path=journal_path, connection_id=connection_id, provider_key=provider_key
        )
        self._ensure_session_journal_paths_safe(journal=journal)
        connection, credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=connection_id
        )
        is_committed: bool = (
            connection is not None
            and credential is not None
            and credential.credential_version >= journal.target_credential_version
        )
        if is_committed:
            await self._finish_reconciled_session_promotion(journal=journal)
            return
        self._roll_back_uncommitted_session_promotion(journal=journal)

    @staticmethod
    def _ensure_session_journal_identity(*, connection_id: str, provider_key: str) -> None:
        """Reject unsafe identifiers before deriving paths for journal recovery.

        Args:
            connection_id (str): Canonical UUID4 used to name the journal and locks.
            provider_key (str): Canonical provider directory name from the connector descriptor.

        Raises:
            ConnectorSecurityError: Either identifier is malformed or could escape its owned root.
        """
        try:
            parsed_connection_id: UUID = UUID(connection_id)
        except ValueError as error:
            raise ConnectorSecurityError("invalid_session_journal") from error
        if (
            parsed_connection_id.version != 4
            or str(parsed_connection_id) != connection_id
            or not _SESSION_PROVIDER_KEY_RE.fullmatch(provider_key)
        ):
            raise ConnectorSecurityError("invalid_session_journal")

    def _ensure_session_journal_parent_paths_safe(self, *, provider_key: str) -> None:
        """Reject unsafe connectors, sessions, and provider ancestors without following links."""
        connectors_dir: Path = self._repository.connectors_dir
        sessions_dir: Path = connectors_dir / "sessions"
        sessions_root: Path = sessions_dir / provider_key
        if any(path.is_symlink() for path in (connectors_dir, sessions_dir, sessions_root)):
            raise ConnectorSecurityError("invalid_session_journal")
        resolved_connectors_dir: Path = connectors_dir.resolve(strict=True)
        resolved_sessions_root: Path = sessions_root.resolve(strict=True)
        if not resolved_sessions_root.is_relative_to(resolved_connectors_dir):
            raise ConnectorSecurityError("invalid_session_journal")

    def _read_session_promotion_journal(
        self, *, journal_path: Path, connection_id: str, provider_key: str
    ) -> SessionPromotionJournalDAO:
        """Load and validate journal identity, JSON schema, and no-follow regular-file status."""
        sessions_root: Path = self._repository.connectors_dir / "sessions" / provider_key
        if any(
            path.is_symlink()
            for path in (self._repository.connectors_dir, sessions_root.parent, sessions_root, journal_path)
        ):
            raise ConnectorSecurityError("invalid_session_journal")
        if not sessions_root.is_dir():
            raise ConnectorSecurityError("invalid_session_journal")
        try:
            file_descriptor: int = os.open(
                path=str(journal_path),
                flags=os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            with os.fdopen(file_descriptor, "rb") as journal_file:
                if not stat.S_ISREG(os.fstat(journal_file.fileno()).st_mode):
                    raise ConnectorSecurityError("invalid_session_journal")
                journal_bytes: bytes = journal_file.read(16_385)
            if len(journal_bytes) > 16_384:
                raise ValueError("journal size limit exceeded")
            journal_payload: object = json.loads(journal_bytes.decode("utf-8"))
            if not isinstance(journal_payload, dict):
                raise ValueError("journal must be an object")
            journal: SessionPromotionJournalDAO = SessionPromotionJournalDAO.model_validate(journal_payload)
        except ConnectorSecurityError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as error:
            raise ConnectorSecurityError("invalid_session_journal") from error
        if journal.connection_id != connection_id or journal.provider_key != provider_key:
            raise ConnectorSecurityError("invalid_session_journal")
        self._ensure_session_journal_paths_safe(journal=journal)
        return journal

    async def _reconcile_orphan_session_journals(self, *, provider_key: str) -> None:
        """Roll back uncommitted journals whose connection row was never committed."""
        sessions_root: Path = self._repository.connectors_dir / "sessions" / provider_key
        if not sessions_root.exists():
            return
        if sessions_root.is_symlink() or not sessions_root.is_dir():
            raise ConnectorSecurityError("invalid_session_journal")
        journal_paths: tuple[Path, ...] = tuple(sorted(sessions_root.glob("*.journal.json")))
        validated_journals: tuple[SessionPromotionJournalDAO, ...] = tuple(
            self._read_session_promotion_journal(
                journal_path=journal_path,
                connection_id=journal_path.name.removesuffix(".journal.json"),
                provider_key=provider_key,
            )
            for journal_path in journal_paths
        )
        for journal in validated_journals:
            async with self._lock_manager.lifecycle_lock(connection_id=journal.connection_id, exclusive=True):
                async with self._lock_manager.session_lease(connection_id=journal.connection_id):
                    connection, _credential = await self._repository.find_connection_and_credential_atomic(
                        connection_id=journal.connection_id
                    )
                    if connection is None:
                        await self._reconcile_session_journal_locked(
                            connection_id=journal.connection_id, provider_key=provider_key
                        )

    async def _finish_reconciled_session_promotion(self, *, journal: SessionPromotionJournalDAO) -> None:
        """Checkpoint SQLite and finish the committed filesystem side before journal removal."""
        await self._repository.checkpoint_wal_full()
        sessions_root: Path = self._repository.connectors_dir / "sessions" / journal.provider_key
        live_session_dir: Path = sessions_root / journal.connection_id
        staging_session_dir: Path = sessions_root / journal.staging_dir
        if not os.path.lexists(live_session_dir) and os.path.lexists(staging_session_dir):
            os.replace(staging_session_dir, live_session_dir)
            self._fsync_directory(path=sessions_root)
        if journal.rollback_dir is not None:
            try:
                self._delete_session_directory_if_present(
                    session_directory=sessions_root / journal.rollback_dir
                )
            except OSError:
                return
        self._fsync_directory(path=sessions_root)
        self._delete_session_directory_if_present(session_directory=staging_session_dir)
        self._delete_session_file_if_present(
            session_file=sessions_root / f"{journal.connection_id}.journal.json"
        )
        self._fsync_directory(path=sessions_root)

    @staticmethod
    def _delete_session_directory_if_present(*, session_directory: Path) -> None:
        """Delete an existing real session directory without suppressing filesystem failures."""
        if not os.path.lexists(session_directory):
            return
        if session_directory.is_symlink() or not session_directory.is_dir():
            raise ConnectorSecurityError("session_path_outside_root")
        shutil.rmtree(session_directory)

    @staticmethod
    def _delete_session_file_if_present(*, session_file: Path) -> None:
        """Unlink an existing journal after the associated session transition is durable."""
        if not os.path.lexists(session_file):
            return
        if session_file.is_symlink() or not session_file.is_file():
            raise ConnectorSecurityError("invalid_session_journal")
        session_file.unlink()

    @staticmethod
    def _fsync_directory(*, path: Path) -> None:
        """Synchronize directory entries after journal and session renames or deletion."""
        directory_descriptor: int = os.open(
            path=str(path), flags=os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            if not stat.S_ISDIR(os.fstat(directory_descriptor).st_mode):
                raise ConnectorSecurityError("session_path_outside_root")
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)

    async def _commit_authenticated_connection(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        adapter_reference: Optional[str],
        auth_result: AuthResultDAO,
        baseline: ConnectBaselineDAO,
    ) -> ConnectionStatusDAO:
        """Validate the captured generation and commit a non-session auth result atomically."""
        async with self._lock_manager.provider_lock(provider_key=descriptor.provider_key):
            current_connection, current_credential, current_bindings = (
                await self._repository.find_by_provider_full(provider_key=descriptor.provider_key)
            )
            await self._ensure_connection_generation_unchanged(
                baseline=baseline,
                request=request,
                descriptor=descriptor,
                auth_result=auth_result,
                current_connection=current_connection,
                current_credential=current_credential,
                current_bindings=current_bindings,
            )
            if baseline.expected_connection_id is None and current_connection is not None:
                return await self._adopt_concurrent_first_connection(
                    request=request,
                    descriptor=descriptor,
                    adapter_reference=adapter_reference,
                    auth_result=auth_result,
                    current_connection=current_connection,
                    current_bindings=current_bindings,
                )
            async with self._lock_manager.lifecycle_lock(
                connection_id=baseline.target_connection_id, exclusive=True
            ):
                current_connection, current_credential, current_bindings = (
                    await self._repository.find_by_provider_full(provider_key=descriptor.provider_key)
                )
                await self._ensure_connection_generation_unchanged(
                    baseline=baseline,
                    request=request,
                    descriptor=descriptor,
                    auth_result=auth_result,
                    current_connection=current_connection,
                    current_credential=current_credential,
                    current_bindings=current_bindings,
                )
                return await self._persist_authenticated_connection(
                    request=request,
                    descriptor=descriptor,
                    adapter_reference=adapter_reference,
                    auth_result=auth_result,
                    baseline=baseline,
                    current_connection=current_connection,
                    current_credential=current_credential,
                    current_bindings=current_bindings,
                )

    async def _ensure_connection_generation_unchanged(
        self,
        *,
        baseline: ConnectBaselineDAO,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        auth_result: AuthResultDAO,
        current_connection: Optional[ProviderConnectionDAO],
        current_credential: Optional[ProviderCredentialDAO],
        current_bindings: tuple[ConnectorBindingDAO, ...],
    ) -> None:
        """Reject stale auth, identity drift and incompatible sibling reconnects before writes."""
        if baseline.expected_connection_id is not None and current_connection is None:
            raise ConnectorStaleAuthorizationError("connection_deleted_during_auth")
        if (
            baseline.expected_connection_id is not None
            and current_connection is not None
            and (
                current_connection.connection_id != baseline.expected_connection_id
                or current_connection.security_version != baseline.expected_security_version
                or current_connection.credential_version != baseline.expected_credential_version
            )
        ):
            raise ConnectorStaleAuthorizationError("connection_changed_during_auth")
        if baseline.expected_connection_id is None and current_connection is not None:
            if (
                current_connection.account_subject is None
                or auth_result.account_subject != current_connection.account_subject
                or auth_result.auth_method is not current_connection.auth_method
            ):
                raise ConnectorAuthError("account_identity_mismatch")
            return
        if current_connection is None:
            return
        if baseline.expected_account_subject is not None or descriptor.provider_key == "google":
            if (
                not auth_result.account_subject
                or auth_result.account_subject != baseline.expected_account_subject
            ):
                raise ConnectorAuthError("account_identity_mismatch")
        sibling_bindings: tuple[ConnectorBindingDAO, ...] = tuple(
            binding for binding in current_bindings if binding.connector_id != request.connector_id
        )
        if sibling_bindings and auth_result.auth_method is not current_connection.auth_method:
            raise ConnectorModeMismatchError("provider_auth_method_mismatch")
        # Google granular consent can remove grants without removing bindings.
        # Identity, auth-method and both generation guards above still apply;
        # publication records actual grants and advances the security version.
        if descriptor.provider_key == "google":
            return
        sibling_scope_union: set[str] = set(baseline.requested_scopes)
        for sibling_binding in sibling_bindings:
            sibling_scope_union.update(self._descriptor_for_binding(sibling_binding).default_scopes)
        if not request.force_reauth and not sibling_scope_union.issubset(auth_result.granted_scopes):
            raise ConnectorScopeError("sibling_scopes_not_covered")

    async def _adopt_concurrent_first_connection(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        adapter_reference: Optional[str],
        auth_result: AuthResultDAO,
        current_connection: ProviderConnectionDAO,
        current_bindings: tuple[ConnectorBindingDAO, ...],
    ) -> ConnectionStatusDAO:
        """Bind a compatible first-connect loser to an already-committed same-account provider."""
        current_binding: Optional[ConnectorBindingDAO] = next(
            (binding for binding in current_bindings if binding.connector_id == request.connector_id), None
        )
        requested_scopes: tuple[str, ...] = tuple(
            sorted(set(request.requested_scopes or descriptor.default_scopes))
        )
        if current_binding is not None:
            raise ConnectorStaleAuthorizationError("concurrent_first_connect_superseded")
        if current_connection.status is not ConnectorStatus.CONNECTED:
            raise ConnectorStaleAuthorizationError("concurrent_first_connect_superseded")
        if not current_connection.auth_method.is_scope_exempt and not set(requested_scopes).issubset(
            current_connection.granted_scopes
        ):
            raise ConnectorStaleAuthorizationError("concurrent_first_connect_superseded")
        persisted_adapter_reference: Optional[str] = self._select_binding_adapter_ref(
            request_adapter_reference=adapter_reference,
            existing_binding=None,
        )
        binding: ConnectorBindingDAO = self._build_binding(
            request=request,
            descriptor=descriptor,
            connection_id=current_connection.connection_id,
            adapter_reference=persisted_adapter_reference,
            auth_result=auth_result,
            credential=None,
            existing_binding=None,
        )
        async with self._lock_manager.lifecycle_lock(
            connection_id=current_connection.connection_id, exclusive=True
        ):
            rechecked_connection, _credential = await self._repository.find_connection_and_credential_atomic(
                connection_id=current_connection.connection_id
            )
            if rechecked_connection is None or rechecked_connection.status is not ConnectorStatus.CONNECTED:
                raise ConnectorStaleAuthorizationError("concurrent_first_connect_superseded")
            return await self._repository.upsert_binding_only(
                binding=binding,
                expected_connection_security_version=rechecked_connection.security_version,
            )

    def _build_authenticated_connection_records(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        adapter_reference: Optional[str],
        auth_result: AuthResultDAO,
        baseline: ConnectBaselineDAO,
        current_connection: Optional[ProviderConnectionDAO],
        current_credential: Optional[ProviderCredentialDAO],
        current_bindings: tuple[ConnectorBindingDAO, ...],
    ) -> tuple[ProviderConnectionDAO, ProviderCredentialDAO, ConnectorBindingDAO]:
        """Build the matching connection, credential and binding values before persistence."""
        merged_credential: ProviderCredentialDAO = self._build_merged_credential(
            auth_result=auth_result,
            current_connection=current_connection,
            current_credential=current_credential,
        )
        target_credential_version: int = (
            current_connection.credential_version + 1 if current_connection else 1
        )
        stored_credential: ProviderCredentialDAO = merged_credential.model_copy(
            update={"credential_version": target_credential_version}
        )
        target_security_version: int = current_connection.security_version + 1 if current_connection else 1
        connection: ProviderConnectionDAO = self._build_provider_connection(
            descriptor=descriptor,
            auth_result=auth_result,
            connection_id=baseline.target_connection_id,
            current_connection=current_connection,
            credential_version=target_credential_version,
            security_version=target_security_version,
        )
        existing_binding: Optional[ConnectorBindingDAO] = next(
            (binding for binding in current_bindings if binding.connector_id == request.connector_id), None
        )
        persisted_adapter_reference: Optional[str] = self._select_binding_adapter_ref(
            request_adapter_reference=adapter_reference,
            existing_binding=existing_binding,
        )
        binding: ConnectorBindingDAO = self._build_binding(
            request=request,
            descriptor=descriptor,
            connection_id=connection.connection_id,
            adapter_reference=persisted_adapter_reference,
            auth_result=auth_result,
            credential=stored_credential,
            existing_binding=existing_binding,
        )
        return connection, stored_credential, binding

    async def _persist_authenticated_connection(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        adapter_reference: Optional[str],
        auth_result: AuthResultDAO,
        baseline: ConnectBaselineDAO,
        current_connection: Optional[ProviderConnectionDAO],
        current_credential: Optional[ProviderCredentialDAO],
        current_bindings: tuple[ConnectorBindingDAO, ...],
    ) -> ConnectionStatusDAO:
        """Build and commit one matching connection, credential and binding generation."""
        connection, stored_credential, binding = self._build_authenticated_connection_records(
            request=request,
            descriptor=descriptor,
            adapter_reference=adapter_reference,
            auth_result=auth_result,
            baseline=baseline,
            current_connection=current_connection,
            current_credential=current_credential,
            current_bindings=current_bindings,
        )
        return await self._repository.commit_connection_atomic(
            connection=connection,
            credential=stored_credential,
            binding=binding,
            expected_connection_id=baseline.expected_connection_id,
            expected_security_version=baseline.expected_security_version,
            expected_credential_version=baseline.expected_credential_version,
        )

    @staticmethod
    def _build_merged_credential(
        *,
        auth_result: AuthResultDAO,
        current_connection: Optional[ProviderConnectionDAO],
        current_credential: Optional[ProviderCredentialDAO],
    ) -> ProviderCredentialDAO:
        """Preserve a refresh token only from the exact still-current auth-method generation."""
        merged_credential: ProviderCredentialDAO = auth_result.credential
        if (
            current_connection is not None
            and current_credential is not None
            and auth_result.auth_method is current_connection.auth_method
            and merged_credential.refresh_token is None
        ):
            merged_credential = merged_credential.model_copy(
                update={"refresh_token": current_credential.refresh_token}
            )
        return merged_credential

    def _build_provider_connection(
        self,
        *,
        descriptor: ConnectorDescriptorDAO,
        auth_result: AuthResultDAO,
        connection_id: str,
        current_connection: Optional[ProviderConnectionDAO],
        credential_version: int,
        security_version: int,
    ) -> ProviderConnectionDAO:
        """Build redacted connection metadata for one credential generation."""
        redactor: SecretRedactor = SecretRedactor(credentials=[auth_result.credential])
        now: datetime = self._clock()
        return ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key=descriptor.provider_key,
            account_label=redactor.redact_text(text=auth_result.account_label),
            account_subject=auth_result.account_subject,
            auth_method=auth_result.auth_method,
            status=ConnectorStatus.CONNECTED,
            granted_scopes=tuple(sorted(set(auth_result.granted_scopes))),
            expires_at=auth_result.expires_at,
            security_version=security_version,
            credential_version=credential_version,
            created_at=current_connection.created_at if current_connection else now,
            updated_at=now,
        )

    def _build_binding(
        self,
        *,
        request: ConnectRequestDAO,
        descriptor: ConnectorDescriptorDAO,
        connection_id: str,
        adapter_reference: Optional[str],
        auth_result: AuthResultDAO,
        credential: Optional[ProviderCredentialDAO],
        existing_binding: Optional[ConnectorBindingDAO],
    ) -> ConnectorBindingDAO:
        """Build a connector binding with secret-free config and redacted cached actions."""
        credentials: list[ProviderCredentialDAO] = [auth_result.credential]
        if credential is not None:
            credentials.append(credential)
        redactor: SecretRedactor = SecretRedactor(credentials=credentials)
        adapter: ConnectorAdapter = self._resolve_adapter(
            connector_id=request.connector_id,
            adapter_ref=adapter_reference,
            config=auth_result.config,
        )
        action_specs = auth_result.discovered_actions or adapter.actions()
        cached_actions = tuple(
            ConnectorActionSpecDAO.model_validate(
                redactor.redact_payload(payload=action.model_dump(mode="python"))
            )
            for action in action_specs
        )
        now: datetime = self._clock()
        return ConnectorBindingDAO(
            connector_id=request.connector_id,
            connection_id=connection_id,
            transport_mode=auth_result.transport_mode,
            adapter_ref=adapter_reference,
            enabled=True,
            config=auth_result.config,
            cached_actions=cached_actions,
            security_version=existing_binding.security_version + 1 if existing_binding else 1,
            created_at=existing_binding.created_at if existing_binding else now,
            updated_at=now,
        )

    def _descriptor_for_status(self, *, connector_id: Optional[str]) -> Optional[ConnectorDescriptorDAO]:
        """Find a pure built-in descriptor or safely inspect a persisted custom adapter reference."""
        if connector_id is None:
            return None
        try:
            return self._registry.get_builtin_descriptor(connector_id=connector_id)
        except UnknownConnectorError:
            adapter_reference: Optional[str] = self._repository.find_adapter_ref_sync(
                connector_id=connector_id
            )
            if adapter_reference is None:
                raise UnknownConnectorError("unknown_connector")
            adapter: ConnectorAdapter = self._resolve_adapter(
                connector_id=connector_id,
                adapter_ref=adapter_reference,
                config=self._repository.find_binding_config_sync(connector_id=connector_id),
            )
            return adapter.descriptor()

    def _descriptor_for_binding(self, binding: ConnectorBindingDAO) -> ConnectorDescriptorDAO:
        """Resolve descriptor metadata for one persisted binding without connecting externally."""
        try:
            return self._registry.get_builtin_descriptor(connector_id=binding.connector_id)
        except UnknownConnectorError:
            adapter, _descriptor = self._adapter_and_descriptor_for_binding(binding=binding)
            return _descriptor

    def _resolve_adapter_for_binding(
        self, *, binding: ConnectorBindingDAO
    ) -> tuple[ConnectorDescriptorDAO, ConnectorAdapter]:
        """Reconstruct the binding's inert adapter for refresh or revoke lifecycle calls."""
        adapter, descriptor = self._adapter_and_descriptor_for_binding(binding=binding)
        return descriptor, adapter

    def _adapter_and_descriptor_for_binding(
        self, *, binding: ConnectorBindingDAO
    ) -> tuple[ConnectorAdapter, ConnectorDescriptorDAO]:
        """Resolve one persisted module:class adapter and its matching descriptor."""
        adapter: ConnectorAdapter = self._resolve_adapter(
            connector_id=binding.connector_id,
            adapter_ref=binding.adapter_ref,
            config=binding.config,
        )
        return adapter, adapter.descriptor()

    def _resolve_adapter(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str],
        config: Mapping[str, object],
    ) -> ConnectorAdapter:
        """Resolve through the injected registry, passing binding config only to the generic MCP adapter.

        Injected registries that predate the additive ``config`` keyword keep working for every
        non-MCP reference because the keyword is only sent for the exact generic MCP adapter.
        """
        if adapter_ref == GENERIC_MCP_ADAPTER_REF:
            return self._registry.resolve(connector_id=connector_id, adapter_ref=adapter_ref, config=config)
        return self._registry.resolve(connector_id=connector_id, adapter_ref=adapter_ref)

    def _build_connection_status(
        self,
        *,
        connector_id: str,
        descriptor: ConnectorDescriptorDAO,
        connection: ProviderConnectionDAO,
        binding: ConnectorBindingDAO,
    ) -> ConnectionStatusDAO:
        """Build one safe status row from active binding and connection facts."""
        return ConnectionStatusDAO(
            connector_id=connector_id,
            connection_id=connection.connection_id,
            provider_key=connection.provider_key,
            display_name=descriptor.display_name,
            account_label=connection.account_label,
            status=connection.status.value,
            auth_method=connection.auth_method,
            granted_scopes=connection.granted_scopes,
            transport_mode=binding.transport_mode,
            expires_at=connection.expires_at,
            is_experimental=descriptor.is_experimental,
            experimental_enabled=self._is_experimental_enabled(descriptor=descriptor),
        )

    def _build_ineligible_status(
        self, *, descriptor: ConnectorDescriptorDAO, report: EligibilityReportDAO
    ) -> ConnectionStatusDAO:
        """Build a not-connected status that explains a pre-DB eligibility gate."""
        return ConnectionStatusDAO(
            connector_id=descriptor.connector_id,
            provider_key=descriptor.provider_key,
            display_name=descriptor.display_name,
            status="not_connected",
            is_experimental=descriptor.is_experimental,
            experimental_enabled=self._is_experimental_enabled(descriptor=descriptor),
            blocked_reason=report.state,
        )

    def _build_not_connected_status(self, *, descriptor: ConnectorDescriptorDAO) -> ConnectionStatusDAO:
        """Build an empty safe status for one eligible connector descriptor."""
        return ConnectionStatusDAO(
            connector_id=descriptor.connector_id,
            provider_key=descriptor.provider_key,
            display_name=descriptor.display_name,
            status="not_connected",
            is_experimental=descriptor.is_experimental,
            experimental_enabled=self._is_experimental_enabled(descriptor=descriptor),
        )

    @staticmethod
    def _is_experimental_enabled(*, descriptor: ConnectorDescriptorDAO) -> bool:
        """Read the exact experimental flag value without trimming or normalizing it."""
        return bool(
            descriptor.experimental_env_var and os.environ.get(descriptor.experimental_env_var) == "1"
        )

    def _ensure_connector_id_not_reserved(self, *, connector_id: str) -> None:
        """Reject a built-in or hidden connector id and a built-in provider key."""
        if self._registry.is_reserved_identifier(identifier=connector_id):
            raise ConnectorConfigError("connector_id_reserved")

    async def _ensure_connector_id_unbound_under_provider_lock(
        self, *, connector_id: str, provider_key: str
    ) -> None:
        """Reject an id or provider key that already has a row, using the read-write lookups."""
        existing_binding: Optional[ConnectorBindingDAO] = await self._repository.find_binding(
            connector_id=connector_id
        )
        existing_connection, _bindings = await self._repository.find_by_provider_with_bindings(
            provider_key=provider_key
        )
        if existing_binding is not None or existing_connection is not None:
            raise ConnectorConfigError("connector_already_registered")

    async def _reset_binding_to_pending_login_locked(
        self, *, connector_id: str, connection_id: str
    ) -> ConnectionStatusDAO:
        """Re-read under the provider and lifecycle locks, close the warm adapter, then commit the reset."""
        binding: Optional[ConnectorBindingDAO] = await self._repository.find_binding(
            connector_id=connector_id
        )
        if binding is None or binding.connection_id != connection_id:
            raise ConnectorNotConnectedError("binding_not_connected")
        connection, _credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=connection_id
        )
        if connection is None:
            raise ConnectorNotConnectedError("binding_not_connected")
        warm_adapter: Optional[ConnectorAdapter] = self._warm_adapters_by_connection_id.pop(
            connection_id, None
        )
        if warm_adapter is not None:
            await self._close_adapter_before_wipe(adapter=warm_adapter)
        now: datetime = self._clock()
        reset_credential_version: int = connection.credential_version + 1
        return await self._repository.commit_connection_atomic(
            connection=connection.model_copy(
                update={
                    "status": ConnectorStatus.NEEDS_LOGIN,
                    "last_error_code": None,
                    "granted_scopes": (),
                    "expires_at": None,
                    "security_version": connection.security_version + 1,
                    "credential_version": reset_credential_version,
                    "updated_at": now,
                }
            ),
            credential=ProviderCredentialDAO.empty(credential_version=reset_credential_version),
            binding=binding.model_copy(
                update={
                    "cached_actions": (),
                    "security_version": binding.security_version + 1,
                    "updated_at": now,
                }
            ),
            expected_connection_id=connection.connection_id,
            expected_security_version=connection.security_version,
            expected_credential_version=connection.credential_version,
        )

    async def _find_binding(self, *, connector_id: str) -> Optional[ConnectorBindingDAO]:
        """Open persistence only for a lifecycle operation and find its binding."""
        await self._open_repository()
        return await self._repository.find_binding(connector_id=connector_id)

    async def _disconnect_locked(
        self,
        *,
        connector_id: str,
        original_binding: ConnectorBindingDAO,
        connection: ProviderConnectionDAO,
        revoke_remote: bool,
        revoke_shared_account: bool,
    ) -> DisconnectResultDAO:
        """Re-read shared state under lifecycle EX and select binding-only or full teardown."""
        current_binding: Optional[ConnectorBindingDAO] = await self._repository.find_binding(
            connector_id=connector_id
        )
        if current_binding is None or current_binding.connection_id != original_binding.connection_id:
            return self._empty_disconnect_result(connector_id=connector_id)
        current_connection, credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=connection.connection_id
        )
        if current_connection is None:
            return self._empty_disconnect_result(connector_id=connector_id)
        all_bindings = await self._repository.find_by_provider_with_bindings(
            provider_key=current_connection.provider_key
        )
        sibling_connectors: tuple[str, ...] = tuple(
            binding.connector_id for binding in all_bindings[1] if binding.connector_id != connector_id
        )
        if sibling_connectors and not revoke_remote:
            binding_removed: bool = await self._repository.delete_binding_only(
                connector_id=connector_id,
                connection_id=current_connection.connection_id,
            )
            return DisconnectResultDAO(
                connector_id=connector_id,
                binding_removed=binding_removed,
                connection_deleted=False,
                shared_connection_retained=True,
                remaining_sibling_connectors=sibling_connectors,
            )
        if sibling_connectors and revoke_remote and not revoke_shared_account:
            raise ConnectorSharedAccountError(
                connector_id=connector_id,
                provider_key=current_connection.provider_key,
                sibling_connectors=sibling_connectors,
            )
        return await self._disconnect_shared_connection(
            connector_id=connector_id,
            binding=current_binding,
            connection=current_connection,
            credential=credential,
            sibling_connectors=sibling_connectors,
            revoke_remote=revoke_remote,
        )

    async def _disconnect_shared_connection(
        self,
        *,
        connector_id: str,
        binding: ConnectorBindingDAO,
        connection: ProviderConnectionDAO,
        credential: Optional[ProviderCredentialDAO],
        sibling_connectors: tuple[str, ...],
        revoke_remote: bool,
    ) -> DisconnectResultDAO:
        """Mark non-admitting, best-effort revoke and close before deleting local or SQLite state."""
        descriptor, adapter = self._resolve_adapter_for_binding(binding=binding)
        adapter = self._warm_adapters_by_connection_id.get(connection.connection_id, adapter)
        session_lease_context = self._session_lease_for_teardown(
            descriptor=descriptor, connection_id=connection.connection_id, adapter=adapter
        )
        async with session_lease_context as borrowed_session_lease:
            await self._repository.mark_connection_non_admitting(
                connection_id=connection.connection_id,
                error_code="revoking" if revoke_remote else "disconnecting",
            )
            warning_messages: list[str] = []
            remote_revoked: bool = False
            if revoke_remote and credential is not None and not credential.is_empty:
                remote_revoked = await self._revoke_remote_best_effort(
                    adapter=adapter,
                    connection=connection,
                    binding=binding,
                    credential=credential,
                    borrowed_session_lease=borrowed_session_lease,
                    warning_messages=warning_messages,
                )
            try:
                await self._close_adapter_before_wipe(adapter=adapter)
            except (Exception, asyncio.CancelledError) as error:
                if isinstance(error, asyncio.CancelledError):
                    raise
                warning_messages.append(self._safe_warning(error=error))
                return self._build_incomplete_disconnect_result(
                    connector_id=connector_id,
                    sibling_connectors=sibling_connectors,
                    remote_revoked=remote_revoked,
                    warning_messages=warning_messages,
                )
            try:
                await self._delete_local_session_dir_inside_sessions_root(
                    descriptor=descriptor,
                    connection_id=connection.connection_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                warning_messages.append(self._safe_warning(error=error))
                return self._build_incomplete_disconnect_result(
                    connector_id=connector_id,
                    sibling_connectors=sibling_connectors,
                    remote_revoked=remote_revoked,
                    warning_messages=warning_messages,
                )
            await self._repository.delete_connection_cascade(connection_id=connection.connection_id)
            return DisconnectResultDAO(
                connector_id=connector_id,
                binding_removed=True,
                connection_deleted=True,
                shared_connection_retained=False,
                removed_sibling_connectors=sibling_connectors if revoke_remote else (),
                remote_revoked=remote_revoked,
                warnings=tuple(warning_messages),
            )

    @asynccontextmanager
    async def _session_lease_for_teardown(
        self, *, descriptor: ConnectorDescriptorDAO, connection_id: str, adapter: ConnectorAdapter
    ) -> AsyncIterator[Optional[SessionLeaseTokenDAO]]:
        """Borrow the resolved adapter's warm lease or briefly acquire the cold session lease."""
        if not descriptor.uses_local_session_dir:
            yield None
            return
        if isinstance(adapter, SessionLeaseProvidingAdapter):
            borrowed_session_lease: Optional[SessionLeaseTokenDAO] = adapter.active_session_lease(
                connection_id=connection_id
            )
            if borrowed_session_lease is not None:
                yield borrowed_session_lease
                return
        async with self._lock_manager.session_lease(connection_id=connection_id) as session_lease:
            yield session_lease

    async def _revoke_remote_best_effort(
        self,
        *,
        adapter: ConnectorAdapter,
        connection: ProviderConnectionDAO,
        binding: ConnectorBindingDAO,
        credential: ProviderCredentialDAO,
        borrowed_session_lease: Optional[SessionLeaseTokenDAO],
        warning_messages: list[str],
    ) -> bool:
        """Attempt provider revocation and record only safe warning text on supported failures."""
        context = ConnectorExecutionContextDAO(
            connection=connection,
            binding=binding,
            credential=credential,
            borrowed_session_lease=borrowed_session_lease,
        )
        try:
            with SecretRedactor(credentials=[credential]).activate():
                await adapter.revoke(context=context)
            return True
        except (ConnectorRevokeUnsupportedError, ConnectorTransportError) as error:
            warning_messages.append(self._safe_warning(error=error))
            return False

    async def _close_adapter_before_wipe(self, *, adapter: ConnectorAdapter) -> None:
        """Bound and settle adapter close before any local session directory is removed."""
        close_task: asyncio.Task[None] = asyncio.create_task(adapter.close())
        try:
            await asyncio.wait_for(asyncio.shield(close_task), timeout=self._close_timeout_seconds)
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(asyncio.shield(close_task), timeout=self._close_timeout_seconds)
            except asyncio.TimeoutError:
                close_task.cancel()
                await asyncio.gather(close_task, return_exceptions=True)
            raise
        except asyncio.TimeoutError:
            close_task.cancel()
            await asyncio.gather(close_task, return_exceptions=True)
            raise ConnectorBusyError("native_close_timeout", native_close_confirmed=False) from None

    async def _delete_local_session_dir_inside_sessions_root(
        self, *, descriptor: ConnectorDescriptorDAO, connection_id: str
    ) -> None:
        """Remove only a real session directory whose resolved path stays inside its provider root."""
        if not descriptor.uses_local_session_dir:
            return
        provider_sessions_root: Path = self._repository.connectors_dir / "sessions" / descriptor.provider_key
        session_directory: Path = provider_sessions_root / connection_id
        if not os.path.lexists(session_directory):
            return
        self._ensure_path_inside_sessions_root(
            provider_sessions_root=provider_sessions_root,
            session_directory=session_directory,
        )
        deletion_task: asyncio.Task[None] = asyncio.create_task(
            asyncio.to_thread(shutil.rmtree, session_directory)
        )
        try:
            await asyncio.shield(deletion_task)
        except asyncio.CancelledError:
            await self._settle_cleanup_task(task=deletion_task)
            raise

    @staticmethod
    def _ensure_path_inside_sessions_root(*, provider_sessions_root: Path, session_directory: Path) -> None:
        """Reject session paths with symlinks or resolved containment outside the provider root."""
        sessions_root: Path = provider_sessions_root.parent
        connectors_dir: Path = sessions_root.parent
        path_parts: tuple[Path, ...] = (
            connectors_dir,
            sessions_root,
            provider_sessions_root,
            session_directory,
        )
        if any(path_part.is_symlink() for path_part in path_parts):
            raise ConnectorSecurityError("session_path_outside_root")
        resolved_root: Path = provider_sessions_root.resolve(strict=True)
        resolved_session: Path = session_directory.resolve(strict=True)
        if not resolved_session.is_relative_to(resolved_root) or resolved_session == resolved_root:
            raise ConnectorSecurityError("session_path_outside_root")

    async def _settle_cleanup_task(self, *, task: asyncio.Task[None]) -> None:
        """Join a shielded cleanup task until its filesystem operation reaches a known outcome."""
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(task)

    @staticmethod
    def _build_incomplete_disconnect_result(
        *,
        connector_id: str,
        sibling_connectors: tuple[str, ...],
        remote_revoked: bool,
        warning_messages: list[str],
    ) -> DisconnectResultDAO:
        """Report a safely retained non-admitting row after incomplete cleanup."""
        return DisconnectResultDAO(
            connector_id=connector_id,
            binding_removed=False,
            connection_deleted=False,
            shared_connection_retained=bool(sibling_connectors),
            remaining_sibling_connectors=sibling_connectors,
            remote_revoked=remote_revoked,
            local_cleanup_completed=False,
            warnings=tuple(warning_messages),
        )

    @staticmethod
    def _empty_disconnect_result(*, connector_id: str) -> DisconnectResultDAO:
        """Build the idempotent result for an absent connector binding."""
        return DisconnectResultDAO(
            connector_id=connector_id,
            binding_removed=False,
            connection_deleted=False,
            shared_connection_retained=False,
        )

    @staticmethod
    def _safe_warning(*, error: BaseException) -> str:
        """Format connector errors without propagating unsafe provider exception content."""
        if isinstance(error, ConnectorError):
            return str(error.error_code or type(error).__name__)
        return type(error).__name__

    @staticmethod
    def _redact_connector_error(*, error: ConnectorError, redactor: SecretRedactor) -> ConnectorError:
        """Preserve typed provider uncertainty and scrub its code and recovery handles."""
        return redactor.redact_connector_error(error=error)

    @staticmethod
    def _ensure_action_id(*, action_id: str) -> None:
        """Accept canonical action identifiers and the two supported policy wildcards."""
        if action_id not in _POLICY_WILDCARDS and not _ACTION_ID_RE.fullmatch(action_id):
            raise ConnectorConfigError("invalid_action_id")
