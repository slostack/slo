"""Typed connector domain values, structural validators and canonical JSON encoding."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, Optional
from urllib.parse import parse_qsl, urlparse
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.connectors.errors import (
    ConnectorBlockedDecisionError,
    ConnectorConfirmationOversizedError,
    ConnectorConfigError,
    ConnectorDisabledError,
    ConnectorSecurityError,
    ConnectorStaleAuthorizationError,
)

__all__ = [
    "ActionAuditEntryDAO",
    "ActionConfirmationPreviewDAO",
    "ActionPolicyDAO",
    "ActionPolicyMode",
    "ActiveBindingSnapshotDAO",
    "ActiveConnectorSnapshotDAO",
    "AdapterAuthRequestDAO",
    "AdapterPreparedActionDAO",
    "AuditDecision",
    "AuditOutcome",
    "AuthorizationSnapshotDAO",
    "AuthorizationSnapshotFactsDAO",
    "AuthResultDAO",
    "ConnectRequestDAO",
    "ConfirmationPreviewContentSectionDAO",
    "ConfirmationPreviewFieldDAO",
    "ConnectionStatusDAO",
    "ConnectorActionClass",
    "ConnectorActionResultDAO",
    "ConnectorActionSpecDAO",
    "ConnectorAuthMethod",
    "ConnectorBindingDAO",
    "ConnectorDescriptorDAO",
    "ConnectorExecutionContextDAO",
    "ConnectorStatus",
    "ConnectorTransportMode",
    "DisconnectResultDAO",
    "EligibilityReportDAO",
    "OAuthProviderConfigDAO",
    "OAuthTokenExchangeDAO",
    "PreparedActionDAO",
    "ProviderConnectionDAO",
    "ProviderCredentialDAO",
    "RefreshResultDAO",
    "SessionLeaseTokenDAO",
    "SessionPromotionJournalDAO",
    "WirePlanStepDAO",
    "canonical_json_bytes",
    "ensure_connector_config_free_of_secrets",
]

_ID_RE: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_ACTION_ID_RE: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_ADAPTER_REF_RE: re.Pattern[str] = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]*:[A-Z][a-zA-Z0-9_]*$")
_HEX64_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{64}$")
_STAGING_DIR_RE: re.Pattern[str] = re.compile(
    r"^\.staging-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_ROLLBACK_DIR_RE: re.Pattern[str] = re.compile(
    r"^\.rollback-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
MAX_CONFIRMATION_PREVIEW_CHARS: int = 65_536
_FORBIDDEN_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "password",
        "secret",
        "api_key",
        "client_secret",
        "session_key",
        "authorization",
    }
)
_SECRET_QUERY_PARTS: tuple[str, ...] = ("token", "secret", "password", "api_key", "authorization", "code")


def _validate_uuid4(*, value: str) -> str:
    """Require a canonical lowercase UUID4 string."""
    parsed_uuid: UUID = UUID(value)
    if parsed_uuid.version != 4 or str(parsed_uuid) != value:
        raise ValueError("Must be a canonical lowercase UUID4 string")
    return value


def _require_aware_utc(*, value: datetime) -> datetime:
    """Require an aware datetime and normalize it to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Datetime must be timezone-aware UTC")
    return value.astimezone(timezone.utc)


def _ensure_identifier(*, value: str, field_name: str) -> str:
    """Validate connector identifiers without echoing supplied values."""
    if not _ID_RE.fullmatch(value):
        raise ValueError(f"{field_name} must match ^[a-z][a-z0-9_]{{1,47}}$")
    return value


def _normalize_json_value(*, value: object) -> object:
    """Detach supported values into finite JSON-compatible structures."""
    if isinstance(value, BaseModel):
        return _normalize_json_value(value=value.model_dump(mode="json"))
    if isinstance(value, Enum):
        return _normalize_json_value(value=value.value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ConnectorConfigError("non_finite_json_value")
        return value
    if isinstance(value, (list, tuple)):
        return [_normalize_json_value(value=member) for member in value]
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ConnectorConfigError("non_string_json_key")
        return {key: _normalize_json_value(value=value[key]) for key in sorted(value)}
    raise ConnectorConfigError("unsupported_canonical_json_type")


def canonical_json_bytes(*, value: object) -> bytes:
    """Encode supported finite values as canonical UTF-8 JSON bytes."""
    normalized_value: object = _normalize_json_value(value=value)
    return json.dumps(
        normalized_value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def ensure_connector_config_free_of_secrets(*, config: Mapping[str, object]) -> None:
    """Reject connector config containing secret-named keys or credential-bearing URLs."""
    for config_key, config_value in config.items():
        if config_key.lower() in _FORBIDDEN_CONFIG_KEYS:
            raise ConnectorSecurityError("secret_in_connector_config")
        _ensure_config_value_free_of_secrets(value=config_value)


def _ensure_config_value_free_of_secrets(*, value: object) -> None:
    """Inspect nested config values without exposing the offending content."""
    if isinstance(value, Mapping):
        ensure_connector_config_free_of_secrets(config=value)
        return
    if isinstance(value, (list, tuple)):
        for member in value:
            _ensure_config_value_free_of_secrets(value=member)
        return
    if not isinstance(value, str):
        return
    parsed_url = urlparse(value)
    if parsed_url.scheme and parsed_url.netloc:
        if parsed_url.username is not None or parsed_url.password is not None:
            raise ConnectorSecurityError("secret_in_connector_config")
        if any(
            any(secret_part in key.lower() for secret_part in _SECRET_QUERY_PARTS)
            for key, _ in parse_qsl(parsed_url.query)
        ):
            raise ConnectorSecurityError("secret_in_connector_config")


class ConnectorAuthMethod(str, Enum):
    """Authentication methods accepted by connector adapters."""

    OAUTH_PKCE = "oauth_pkce"
    OAUTH_MCP = "oauth_mcp"
    API_TOKEN = "api_token"
    TDLIB_PHONE = "tdlib_phone"
    EXPERIMENTAL_QR = "experimental_qr"
    NONE = "none"

    @property
    def is_scope_exempt(self) -> bool:
        """Report whether this method has no OAuth scopes to check.

        True for ``API_TOKEN`` and ``NONE``. This is the single owner of that rule.

        Returns:
            bool: True when scope-set checks must be skipped.
        """
        return self in (ConnectorAuthMethod.API_TOKEN, ConnectorAuthMethod.NONE)


class ConnectorStatus(str, Enum):
    """Persisted provider connection states."""

    CONNECTED = "connected"
    REAUTH_REQUIRED = "reauth_required"
    NEEDS_LOGIN = "needs_login"


class ConnectorTransportMode(str, Enum):
    """Transport used by a connector adapter."""

    NATIVE = "native"
    MCP_STDIO = "mcp_stdio"
    MCP_HTTP = "mcp_http"


class ConnectorActionClass(str, Enum):
    """Whether a connector action reads data or mutates provider state."""

    READ = "read"
    MUTATING = "mutating"


class ActionPolicyMode(str, Enum):
    """Configured disposition for a connector action."""

    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


class AuditOutcome(str, Enum):
    """Durable action outcome, preserving partial and uncertain writes."""

    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    BLOCKED = "blocked"
    UNCERTAIN = "uncertain"
    CANCELLED = "cancelled"


AuditDecision = Literal[
    "allowed",
    "confirmed",
    "denied_policy",
    "denied_scope",
    "denied_user",
    "denied_headless",
    "denied_stale",
    "denied_oversized",
    "blocked_unavailable",
    "cancelled",
]


class LockWaitLimitsDAO(BaseModel):
    """Separate a lock's own start-up time from waiting on another owner.

    Start-up (in-process gate, lock file, flock worker thread, first flock attempt) may take up to
    ``startup_budget_seconds`` on a loaded host. Only an owner actually seen holding the lock, still
    holding it after ``contention_window_seconds``, makes the lock unavailable early.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    startup_budget_seconds: float = Field(gt=0, description="Longest wall time for the whole acquisition.")
    contention_window_seconds: float = Field(
        gt=0, description="How long another owner may keep the lock after it was first seen held."
    )


class SessionLeaseTokenDAO(BaseModel):
    """Typed proof for borrowing a connection's already-held local session lease."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connection_id: str = Field(description="UUID4 of the connection whose session lock is held.")
    lease_id: str = Field(description="UUID4 identifying this in-process session lease.")
    acquired_at: datetime = Field(description="UTC time at which this session lease was acquired.")

    @field_validator("connection_id", "lease_id")
    @classmethod
    def _check_uuids(cls, value: str) -> str:
        """Reject noncanonical UUID4 values on lease boundaries."""
        return _validate_uuid4(value=value)

    @field_validator("acquired_at")
    @classmethod
    def _check_utc(cls, value: datetime) -> datetime:
        """Normalize lease acquisition time to aware UTC."""
        return _require_aware_utc(value=value)


class ConnectorDescriptorDAO(BaseModel):
    """Pure connector capabilities used before opening persistence."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Canonical connector identifier.")
    display_name: str = Field(min_length=1, description="Human-readable connector name.")
    provider_key: str = Field(description="Shared provider account key.")
    supported_auth_methods: tuple[ConnectorAuthMethod, ...] = Field(
        min_length=1, description="Supported authentication methods."
    )
    default_transport_mode: ConnectorTransportMode = Field(description="Default adapter transport mode.")
    default_scopes: tuple[str, ...] = Field(
        default=(), description="Default provider scopes requested at authentication."
    )
    is_experimental: bool = Field(
        default=False, description="Whether the connector requires experimental eligibility checks."
    )
    experimental_env_var: Optional[str] = Field(
        default=None, description="Environment variable enabling experimental use."
    )
    blocked_decision_id: Optional[str] = Field(
        default=None, description="Unresolved product decision blocking this connector."
    )
    uses_local_session_dir: bool = Field(
        default=False, description="Whether adapter auth owns a local session directory."
    )
    required_config_keys: tuple[str, ...] = Field(
        default=(), description="Configuration keys required by this adapter."
    )

    @field_validator("connector_id", "provider_key")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        """Validate canonical connector and provider identifiers."""
        return _ensure_identifier(value=value, field_name="identifier")

    @model_validator(mode="after")
    def _require_env_var_when_experimental(self) -> "ConnectorDescriptorDAO":
        """Require an enablement variable for experimental connectors."""
        if self.is_experimental and not self.experimental_env_var:
            raise ValueError("Experimental connectors must declare experimental_env_var")
        return self


class ConnectorActionSpecDAO(BaseModel):
    """Declared connector action metadata cached independently from execution policy."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    action_id: str = Field(description="Canonical action identifier.")
    upstream_tool_name: Optional[str] = Field(
        default=None, description="Provider tool name when the action maps to one."
    )
    description: str = Field(min_length=1, description="User-facing description of the action.")
    action_class: ConnectorActionClass = Field(
        default=ConnectorActionClass.MUTATING, description="Read or mutation classification."
    )
    required_scopes: tuple[str, ...] = Field(
        default=(), description="Provider scopes required for this action."
    )
    accepted_scope_sets: tuple[tuple[str, ...], ...] = Field(
        default=(), description="Alternative complete scope sets accepted by the action."
    )
    requires_preparation_read: bool = Field(
        default=False, description="Whether preparation must read current provider state."
    )
    input_json_schema: dict[str, object] = Field(
        default_factory=dict, description="Detached JSON schema for action arguments."
    )
    confirmation_template: Optional[str] = Field(
        default=None, description="Template used to describe a confirmation preview."
    )

    @field_validator("action_id")
    @classmethod
    def _validate_action_id(cls, value: str) -> str:
        """Require a canonical action identifier."""
        if not _ACTION_ID_RE.fullmatch(value):
            raise ValueError("action_id must match ^[a-z][a-z0-9_]{1,63}$")
        return value

    @field_validator("upstream_tool_name")
    @classmethod
    def _validate_upstream_name(cls, value: Optional[str]) -> Optional[str]:
        """Bound optional upstream tool names."""
        if value is not None and not 1 <= len(value) <= 128:
            raise ValueError("upstream_tool_name must be 1..128 chars")
        return value


class ProviderCredentialDAO(BaseModel):
    """As-is provider credentials; secret fields never appear in model repr output."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    credential_version: int = Field(
        default=1, ge=1, description="Credential generation matched by the connection row."
    )
    access_token: Optional[str] = Field(
        default=None, repr=False, description="Plaintext access token held only in credential storage."
    )
    refresh_token: Optional[str] = Field(
        default=None, repr=False, description="Plaintext refresh token held only in credential storage."
    )
    token_type: Optional[str] = Field(default=None, description="Provider token type, such as Bearer.")
    session_key: Optional[str] = Field(
        default=None, repr=False, description="Plaintext native session key required by the adapter."
    )
    extra_secrets: dict[str, str] = Field(
        default_factory=dict, repr=False, description="Bounded extra provider secrets excluded from repr."
    )

    @model_validator(mode="after")
    def _validate_secret_bounds(self) -> "ProviderCredentialDAO":
        """Enforce redaction length and size bounds; an empty credential is valid."""
        for field_name in ("access_token", "refresh_token", "session_key"):
            secret_value: Optional[str] = getattr(self, field_name)
            if secret_value is not None and len(secret_value) < 6:
                raise ValueError(f"{field_name} must be at least 6 chars")
        if len(self.extra_secrets) > 16 or len(json.dumps(self.extra_secrets).encode("utf-8")) > 8192:
            raise ValueError("extra_secrets exceeds 16 keys or 8 KiB UTF-8 bound")
        if any(
            not secret_key or len(secret_value) < 6 for secret_key, secret_value in self.extra_secrets.items()
        ):
            raise ValueError("extra_secrets keys must be non-empty and values must be at least 6 chars")
        return self

    @classmethod
    def empty(cls, *, credential_version: int) -> "ProviderCredentialDAO":
        """Build a credential holding no secret.

        Args:
            credential_version (int): Generation matched by the connection row.

        Returns:
            ProviderCredentialDAO: Every secret field unset and ``extra_secrets == {}``.
        """
        return cls(credential_version=credential_version)

    @property
    def is_empty(self) -> bool:
        """Report whether access token, refresh token, session key and extra secrets hold nothing.

        ``token_type`` is not a secret and is ignored. This is the single owner of the
        empty-credential rule.

        Returns:
            bool: True when no secret is stored.
        """
        return not any((self.access_token, self.refresh_token, self.session_key, self.extra_secrets))


class ProviderConnectionDAO(BaseModel):
    """Provider account metadata with independently versioned security and credentials."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connection_id: str = Field(description="Canonical UUID4 connection identifier.")
    provider_key: str = Field(description="Canonical provider account key.")
    account_label: str = Field(min_length=1, description="Redacted display label for the provider account.")
    account_subject: Optional[str] = Field(
        default=None, description="Stable provider subject when available."
    )
    auth_method: ConnectorAuthMethod = Field(description="Authentication method used for this connection.")
    status: ConnectorStatus = Field(description="Persisted connection admission state.")
    granted_scopes: tuple[str, ...] = Field(default=(), description="Sorted granted provider scopes.")
    expires_at: Optional[datetime] = Field(
        default=None, description="Aware UTC access-token expiry, or no expiry."
    )
    last_error_code: Optional[str] = Field(
        default=None, description="Safe non-secret code for the latest connection error."
    )
    security_version: int = Field(
        default=1, ge=1, description="Monotonic generation for security-affecting state."
    )
    credential_version: int = Field(
        default=1, ge=1, description="Monotonic generation matching the credential row."
    )
    created_at: datetime = Field(description="Aware UTC connection creation time.")
    updated_at: datetime = Field(description="Aware UTC connection update time.")

    @field_validator("connection_id")
    @classmethod
    def _check_connection_id(cls, value: str) -> str:
        """Require a canonical UUID4 connection identifier."""
        return _validate_uuid4(value=value)

    @field_validator("provider_key")
    @classmethod
    def _check_provider_key(cls, value: str) -> str:
        """Require a canonical provider identifier."""
        return _ensure_identifier(value=value, field_name="provider_key")

    @field_validator("expires_at")
    @classmethod
    def _check_expires_at(cls, value: Optional[datetime]) -> Optional[datetime]:
        """Normalize a present access-token expiry to UTC."""
        return _require_aware_utc(value=value) if value is not None else None

    @field_validator("created_at", "updated_at")
    @classmethod
    def _check_timestamps(cls, value: datetime) -> datetime:
        """Normalize persisted connection timestamps to UTC."""
        return _require_aware_utc(value=value)

    def ensure_credential_present_when_connected(self, *, credential: ProviderCredentialDAO) -> None:
        """Reject a connected connection that needs a secret but holds an empty credential.

        Args:
            credential (ProviderCredentialDAO): Credential committed together with this connection.

        Raises:
            ConnectorConfigError: ``connected_connection_needs_credential`` when the status is
                connected, the auth method is not ``none`` and the credential is empty.
        """
        if (
            self.status is ConnectorStatus.CONNECTED
            and self.auth_method is not ConnectorAuthMethod.NONE
            and credential.is_empty
        ):
            raise ConnectorConfigError("connected_connection_needs_credential")


class ConnectorBindingDAO(BaseModel):
    """Connector-specific transport and configuration attached to a provider connection."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Canonical connector identifier.")
    connection_id: str = Field(description="UUID4 connection referenced by this binding.")
    transport_mode: ConnectorTransportMode = Field(description="Adapter transport mode.")
    adapter_ref: Optional[str] = Field(
        default=None, description="Trusted module:class adapter reference, when custom."
    )
    enabled: bool = Field(default=True, description="Whether the binding is enabled.")
    config: dict[str, object] = Field(
        default_factory=dict, description="Secret-free detached adapter configuration."
    )
    cached_actions: tuple[ConnectorActionSpecDAO, ...] = Field(
        default=(), description="Redacted cached action declarations."
    )
    security_version: int = Field(default=1, ge=1, description="Monotonic binding security generation.")
    created_at: datetime = Field(description="Aware UTC binding creation time.")
    updated_at: datetime = Field(description="Aware UTC binding update time.")

    @field_validator("connector_id")
    @classmethod
    def _check_connector_id(cls, value: str) -> str:
        """Require a canonical connector identifier."""
        return _ensure_identifier(value=value, field_name="connector_id")

    @field_validator("connection_id")
    @classmethod
    def _check_connection_id(cls, value: str) -> str:
        """Require a canonical UUID4 connection identifier."""
        return _validate_uuid4(value=value)

    @field_validator("adapter_ref")
    @classmethod
    def _validate_adapter_ref(cls, value: Optional[str]) -> Optional[str]:
        """Validate the persisted Python module:class adapter reference."""
        if value is not None and not _ADAPTER_REF_RE.fullmatch(value):
            raise ValueError("adapter_ref must match pkg.mod:Class")
        return value

    @field_validator("created_at", "updated_at")
    @classmethod
    def _check_timestamps(cls, value: datetime) -> datetime:
        """Normalize persisted binding timestamps to UTC."""
        return _require_aware_utc(value=value)

    @field_validator("config")
    @classmethod
    def _check_config(cls, value: dict[str, object]) -> dict[str, object]:
        """Reject secret-bearing config before accepting a binding DAO."""
        ensure_connector_config_free_of_secrets(config=value)
        return dict(value)


class ConnectorExecutionContextDAO(BaseModel):
    """Adapter input combining one matched connection, binding, credential and optional lease."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connection: ProviderConnectionDAO = Field(description="Committed provider connection facts.")
    binding: ConnectorBindingDAO = Field(description="Committed connector-specific binding.")
    credential: ProviderCredentialDAO = Field(description="Credential matching the connection version.")
    borrowed_session_lease: Optional[SessionLeaseTokenDAO] = Field(
        default=None, description="Same-owner session lease when borrowed."
    )
    reconciliation_ids: dict[str, str] = Field(
        default_factory=dict,
        description="Per-call external recovery handles retained across errors and cancellation.",
    )

    @model_validator(mode="after")
    def _enforce_identity_and_version_match(self) -> "ConnectorExecutionContextDAO":
        """Require all context records and any borrowed lease to share one connection generation."""
        if self.binding.connection_id != self.connection.connection_id:
            raise ValueError("binding.connection_id must match connection.connection_id")
        if self.credential.credential_version != self.connection.credential_version:
            raise ValueError("credential.credential_version must match connection.credential_version")
        if (
            self.borrowed_session_lease is not None
            and self.borrowed_session_lease.connection_id != self.connection.connection_id
        ):
            raise ValueError("borrowed_session_lease.connection_id must match connection.connection_id")
        return self


class ConnectRequestDAO(BaseModel):
    """Validated user intent for connecting one connector."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Canonical connector identifier to connect.")
    adapter_reference: Optional[str] = Field(
        default=None, description="Explicit custom adapter module:class reference."
    )
    auth_method: Optional[ConnectorAuthMethod] = Field(
        default=None, description="Requested auth method, or adapter default."
    )
    requested_scopes: tuple[str, ...] = Field(
        default=(), description="Provider scopes requested by the user."
    )
    acknowledged_risk: bool = Field(
        default=False, description="Whether experimental risk was explicitly acknowledged."
    )
    force_reauth: bool = Field(default=False, description="Whether to bypass compatible connection reuse.")
    config: dict[str, object] = Field(
        default_factory=dict, description="Secret-free connector configuration."
    )

    @field_validator("connector_id")
    @classmethod
    def _check_connector_id(cls, value: str) -> str:
        """Require a canonical connector identifier."""
        return _ensure_identifier(value=value, field_name="connector_id")

    @field_validator("adapter_reference")
    @classmethod
    def _check_adapter_ref(cls, value: Optional[str]) -> Optional[str]:
        """Validate an explicit custom adapter reference."""
        if value is not None and not _ADAPTER_REF_RE.fullmatch(value):
            raise ValueError("adapter_reference must match pkg.mod:Class")
        return value

    @field_validator("config")
    @classmethod
    def _check_config(cls, value: dict[str, object]) -> dict[str, object]:
        """Reject secret-bearing connector configuration."""
        ensure_connector_config_free_of_secrets(config=value)
        return dict(value)


class AdapterAuthRequestDAO(BaseModel):
    """Transient adapter authentication input assembled by the connector service."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Canonical connector identifier.")
    provider_key: str = Field(description="Shared provider account key.")
    target_connection_id: str = Field(description="Preallocated UUID4 connection identifier.")
    auth_method: Optional[ConnectorAuthMethod] = Field(
        default=None, description="Selected authentication method."
    )
    requested_scopes: tuple[str, ...] = Field(default=(), description="Scopes requested from the provider.")
    existing_connection_id: Optional[str] = Field(
        default=None, description="Existing connection UUID4 when reconnecting."
    )
    existing_credential: Optional[ProviderCredentialDAO] = Field(
        default=None, description="Prior credential passed only for adapter-specific reauthentication."
    )
    expected_account_label: Optional[str] = Field(
        default=None, description="Prior display label, if available."
    )
    expected_account_subject: Optional[str] = Field(
        default=None, description="Prior provider subject, if available."
    )
    force_reauth: bool = Field(default=False, description="Whether reauthentication was explicitly forced.")
    acknowledged_risk: bool = Field(default=False, description="Whether experimental risk was acknowledged.")
    staging_session_dir: Optional[str] = Field(
        default=None, description="Relative staging directory name for native sessions."
    )
    config: dict[str, object] = Field(default_factory=dict, description="Secret-free adapter configuration.")

    @field_validator("connector_id", "provider_key")
    @classmethod
    def _check_ids(cls, value: str) -> str:
        """Validate canonical connector and provider identifiers."""
        return _ensure_identifier(value=value, field_name="identifier")

    @field_validator("target_connection_id")
    @classmethod
    def _check_target_id(cls, value: str) -> str:
        """Require a canonical UUID4 target connection identifier."""
        return _validate_uuid4(value=value)

    @field_validator("existing_connection_id")
    @classmethod
    def _check_existing_id(cls, value: Optional[str]) -> Optional[str]:
        """Validate a present existing connection identifier."""
        return _validate_uuid4(value=value) if value is not None else None

    @field_validator("config")
    @classmethod
    def _check_config(cls, value: dict[str, object]) -> dict[str, object]:
        """Reject secret-bearing adapter config."""
        ensure_connector_config_free_of_secrets(config=value)
        return dict(value)


class AuthResultDAO(BaseModel):
    """Validated successful adapter authentication output."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    account_label: str = Field(
        min_length=1, description="Provider account label, scrubbed before persistence."
    )
    account_subject: Optional[str] = Field(
        default=None, description="Stable provider account subject, when supplied."
    )
    auth_method: ConnectorAuthMethod = Field(description="Authentication method used by the adapter.")
    transport_mode: ConnectorTransportMode = Field(
        description="Adapter transport mode for the resulting binding."
    )
    granted_scopes: tuple[str, ...] = Field(
        default=(), description="Scopes actually granted by the provider."
    )
    expires_at: Optional[datetime] = Field(
        default=None, description="Aware UTC access-token expiry when provided."
    )
    credential: ProviderCredentialDAO = Field(description="As-is credential returned by authentication.")
    config: dict[str, object] = Field(
        default_factory=dict, description="Secret-free connector configuration returned by auth."
    )
    discovered_actions: Optional[tuple[ConnectorActionSpecDAO, ...]] = Field(
        default=None, description="Optional discovered action declarations."
    )
    warnings: tuple[str, ...] = Field(
        default=(),
        description="Safe, redacted operator warnings from authentication, such as skipped MCP tools.",
    )

    @field_validator("expires_at")
    @classmethod
    def _check_expires_at(cls, value: Optional[datetime]) -> Optional[datetime]:
        """Normalize a present credential expiry to UTC."""
        return _require_aware_utc(value=value) if value is not None else None

    @field_validator("config")
    @classmethod
    def _check_config(cls, value: dict[str, object]) -> dict[str, object]:
        """Reject secret-bearing authentication config."""
        ensure_connector_config_free_of_secrets(config=value)
        return dict(value)


class RefreshResultDAO(BaseModel):
    """Adapter token refresh output; absent granted scopes preserve current grants."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    credential: ProviderCredentialDAO = Field(description="Rotated credential returned by the adapter.")
    expires_at: Optional[datetime] = Field(
        default=None, description="Aware UTC access-token expiry after refresh."
    )
    granted_scopes: Optional[tuple[str, ...]] = Field(
        default=None, description="New scopes, or absent to preserve existing grants."
    )
    account_subject: Optional[str] = Field(
        default=None, description="Updated provider subject, when returned."
    )
    account_label: Optional[str] = Field(
        default=None, description="Updated provider account label, when returned."
    )

    @field_validator("expires_at")
    @classmethod
    def _check_expires_at(cls, value: Optional[datetime]) -> Optional[datetime]:
        """Normalize a present refreshed expiry to UTC."""
        return _require_aware_utc(value=value) if value is not None else None


class ActionPolicyDAO(BaseModel):
    """Persisted policy decision for one connector action."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    policy_id: str = Field(description="UUID4 policy record identifier.")
    connector_id: str = Field(description="Canonical connector identifier.")
    action_id: str = Field(description="Canonical action identifier or policy wildcard.")
    mode: ActionPolicyMode = Field(description="Allow, confirm or deny decision.")
    updated_at: datetime = Field(description="Aware UTC policy update time.")

    @field_validator("policy_id")
    @classmethod
    def _check_policy_id(cls, value: str) -> str:
        """Require a canonical UUID4 policy identifier."""
        return _validate_uuid4(value=value)

    @field_validator("connector_id")
    @classmethod
    def _check_connector_id(cls, value: str) -> str:
        """Require a canonical connector identifier."""
        return _ensure_identifier(value=value, field_name="connector_id")

    @field_validator("action_id")
    @classmethod
    def _check_action_id(cls, value: str) -> str:
        """Validate a concrete action identifier or supported wildcard."""
        if value not in {"*read", "*mutating"} and not _ACTION_ID_RE.fullmatch(value):
            raise ValueError("action_id must match ^[a-z][a-z0-9_]{1,63}$ or be '*read'/'*mutating'")
        return value

    @field_validator("updated_at")
    @classmethod
    def _check_utc(cls, value: datetime) -> datetime:
        """Normalize policy update time to UTC."""
        return _require_aware_utc(value=value)


class ActionAuditEntryDAO(BaseModel):
    """Redacted audit facts retained independently from connection deletion."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    audit_id: str = Field(description="UUID4 audit record identifier.")
    connector_id: str = Field(description="Connector identifier recorded for this action.")
    connection_id: Optional[str] = Field(
        default=None, description="Connection UUID4, when the action had one."
    )
    action_id: str = Field(description="Action identifier recorded for the attempt.")
    action_class: ConnectorActionClass = Field(description="Read or mutation classification.")
    decision: AuditDecision = Field(description="Policy and user decision category.")
    outcome: AuditOutcome = Field(description="Final truthful action outcome.")
    summary_redacted: str = Field(
        max_length=512, description="Secret-scrubbed summary bounded to 512 characters."
    )
    created_at: datetime = Field(description="Aware UTC audit timestamp.")

    @field_validator("audit_id")
    @classmethod
    def _check_audit_id(cls, value: str) -> str:
        """Require a canonical UUID4 audit identifier."""
        return _validate_uuid4(value=value)

    @field_validator("connector_id")
    @classmethod
    def _check_connector_id(cls, value: str) -> str:
        """Require a canonical connector identifier."""
        return _ensure_identifier(value=value, field_name="connector_id")

    @field_validator("connection_id")
    @classmethod
    def _check_connection_id(cls, value: Optional[str]) -> Optional[str]:
        """Validate an optional connection identifier."""
        return _validate_uuid4(value=value) if value is not None else None

    @field_validator("created_at")
    @classmethod
    def _check_utc(cls, value: datetime) -> datetime:
        """Normalize audit creation time to UTC."""
        return _require_aware_utc(value=value)


def _ensure_binding_matches_connection(
    *, binding: ConnectorBindingDAO, connection: ProviderConnectionDAO
) -> None:
    """Raise ValueError unless the binding references the paired connection.

    Args:
        binding (ConnectorBindingDAO): Binding whose ``connection_id`` is checked.
        connection (ProviderConnectionDAO): Connection the binding must reference.

    Raises:
        ValueError: ``binding.connection_id`` differs from ``connection.connection_id``.
    """
    if binding.connection_id != connection.connection_id:
        raise ValueError("binding.connection_id must match connection.connection_id")


class ActiveBindingSnapshotDAO(BaseModel):
    """One active binding paired with its provider connection."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    binding: ConnectorBindingDAO = Field(description="Active connector binding.")
    connection: ProviderConnectionDAO = Field(description="Provider connection referenced by binding.")

    @model_validator(mode="after")
    def _check_pair(self) -> "ActiveBindingSnapshotDAO":
        """Require the binding and connection identifiers to agree."""
        _ensure_binding_matches_connection(binding=self.binding, connection=self.connection)
        return self


class BindingInspectionDAO(BaseModel):
    """Read-only binding + connection pair, any status, without credential values."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    binding: ConnectorBindingDAO = Field(description="Persisted connector binding, including config.")
    connection: ProviderConnectionDAO = Field(description="Provider connection referenced by the binding.")
    credential_empty: bool = Field(
        description="ProviderCredentialDAO.is_empty of the paired credential row; the value itself is never exposed."
    )

    @model_validator(mode="after")
    def _check_pair(self) -> "BindingInspectionDAO":
        """Require the binding and connection identifiers to agree."""
        _ensure_binding_matches_connection(binding=self.binding, connection=self.connection)
        return self


class ActiveConnectorSnapshotDAO(BaseModel):
    """Read-only active connection and binding snapshot without credentials."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    bindings: tuple[ActiveBindingSnapshotDAO, ...] = Field(
        default=(), description="Bindings and active connections in the snapshot."
    )


class AuthorizationSnapshotFactsDAO(BaseModel):
    """Raw committed facts loaded for later authorization policy evaluation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connection: ProviderConnectionDAO = Field(description="Committed provider connection facts.")
    binding: ConnectorBindingDAO = Field(description="Committed connector binding facts.")
    action_spec: ConnectorActionSpecDAO = Field(description="Cached declaration for the requested action.")
    policies: tuple[ActionPolicyDAO, ...] = Field(
        default=(), description="Committed policy rows for the binding."
    )

    @model_validator(mode="after")
    def _check_pair(self) -> "AuthorizationSnapshotFactsDAO":
        """Require facts to refer to the same provider connection."""
        if self.binding.connection_id != self.connection.connection_id:
            raise ValueError("binding.connection_id must match connection.connection_id")
        return self


class AuthorizationSnapshotDAO(BaseModel):
    """Final authorization snapshot bound to connection and binding security generations."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Connector identifier admitted for the action.")
    connection_id: str = Field(description="Connection UUID4 used for admission.")
    connection_security_version: int = Field(
        ge=1, description="Connection security generation checked at admission."
    )
    binding_security_version: int = Field(
        ge=1, description="Binding security generation checked at admission."
    )
    credential_version: int = Field(ge=1, description="Credential generation checked at admission.")
    account_subject: Optional[str] = Field(description="Provider subject captured at authorization.")
    account_label: str = Field(description="Redacted account label captured at authorization.")
    status: ConnectorStatus = Field(description="Connection state captured at authorization.")
    auth_method: ConnectorAuthMethod = Field(description="Connection authentication method.")
    granted_scopes: tuple[str, ...] = Field(description="Provider scopes captured at authorization.")
    transport_mode: ConnectorTransportMode = Field(
        description="Binding transport mode captured at authorization."
    )
    enabled: bool = Field(description="Whether the binding was enabled at authorization.")
    resolved_policy: Optional[ActionPolicyMode] = Field(
        description="Policy mode resolved by the evaluator, absent when Stage A blocks earlier."
    )
    action_id: str = Field(description="Action identifier admitted by the snapshot.")
    action_spec_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="SHA-256 digest of the action declaration."
    )
    authorization_fingerprint: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="Stable fingerprint excluding credential rotation."
    )


class ConfirmationPreviewFieldDAO(BaseModel):
    """One labelled field shown in a user confirmation preview."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    label: str = Field(min_length=1, description="Visible field label.")
    value: str = Field(description="Redacted field value displayed to the user.")


class ConfirmationPreviewContentSectionDAO(BaseModel):
    """One formatted content section with exact persisted-preview counts and digest."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    title: str = Field(min_length=1, description="Visible section title.")
    content: str = Field(description="Redacted section content.")
    content_format: Literal["plain", "markdown", "html", "json", "operations"] = Field(
        default="plain", description="Rendering format for content."
    )
    char_count: int = Field(ge=0, description="Unicode character count of content.")
    byte_count: int = Field(ge=0, description="UTF-8 byte count of content.")
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="SHA-256 digest of content bytes.")


class ActionConfirmationPreviewDAO(BaseModel):
    """Redacted, bounded user-visible confirmation preview."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    headline: str = Field(min_length=1, description="User-facing action summary.")
    target_fields: tuple[ConfirmationPreviewFieldDAO, ...] = Field(
        description="Redacted target details shown for confirmation."
    )
    content_sections: tuple[ConfirmationPreviewContentSectionDAO, ...] = Field(
        default=(), description="Redacted content sections shown for confirmation."
    )
    total_chars: int = Field(ge=0, description="Total preview character count after redaction.")
    total_bytes: int = Field(ge=0, description="Total preview UTF-8 byte count after redaction.")
    is_oversized: bool = Field(default=False, description="Whether the preview exceeds the confirmation cap.")
    oversized_cap_chars: int = Field(
        default=MAX_CONFIRMATION_PREVIEW_CHARS, description="Fixed maximum preview character count."
    )

    @model_validator(mode="after")
    def _enforce_oversized_flag(self) -> "ActionConfirmationPreviewDAO":
        """Require the fixed cap and a matching oversized flag."""
        if self.oversized_cap_chars != MAX_CONFIRMATION_PREVIEW_CHARS:
            raise ValueError("oversized_cap_chars must equal MAX_CONFIRMATION_PREVIEW_CHARS")
        if self.is_oversized != (self.total_chars > self.oversized_cap_chars):
            raise ValueError("is_oversized must match total_chars > oversized_cap_chars")
        return self


class WirePlanStepDAO(BaseModel):
    """One immutable step in an adapter's multi-step provider mutation plan."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    step_id: str = Field(min_length=1, description="Stable identifier for this plan step.")
    method: str = Field(min_length=1, description="Provider HTTP method or operation name.")
    target_template: str = Field(min_length=1, description="Allowed provider target template.")
    body_json: str = Field(description="Canonical JSON request body for the step.")
    allowed_response_bindings: tuple[str, ...] = Field(
        default=(), description="Response values available to later steps."
    )


class AdapterPreparedActionDAO(BaseModel):
    """Adapter-produced prepared action before service authorization finalization."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Connector identifier preparing the action.")
    action_id: str = Field(description="Action identifier being prepared.")
    canonical_arguments_json: str = Field(description="Canonical JSON of validated action arguments.")
    wire_plan_json: str = Field(description="Serialized adapter wire plan.")
    wire_plan_steps: tuple[WirePlanStepDAO, ...] = Field(
        default=(), description="Typed ordered provider request steps."
    )
    confirmation_preview: ActionConfirmationPreviewDAO = Field(
        description="Redacted preview shown before mutation."
    )
    audit_summary_redacted: str = Field(
        max_length=512, description="Redacted summary stored in the audit log."
    )


class PreparedActionDAO(BaseModel):
    """Service-finalized immutable execution plan bound to authorization and preview integrity."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Connector identifier authorized for execution.")
    action_id: str = Field(description="Action identifier authorized for execution.")
    canonical_arguments_json: str = Field(description="Canonical JSON arguments bound into the plan.")
    wire_plan_json: str = Field(description="Adapter's serialized provider operation plan.")
    wire_plan_steps: tuple[WirePlanStepDAO, ...] = Field(
        default=(), description="Typed ordered provider request steps."
    )
    authorization_fingerprint: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="Security fingerprint captured during preparation."
    )
    confirmation_preview: ActionConfirmationPreviewDAO = Field(
        description="Exact redacted preview approved by the user."
    )
    audit_summary_redacted: str = Field(max_length=512, description="Redacted summary for durable auditing.")
    payload_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="Digest covering immutable plan data and preview."
    )

    def ensure_confirmable_size(self) -> None:
        """Reject a preview too large for the user confirmation surface."""
        if self.confirmation_preview.is_oversized:
            raise ConnectorConfirmationOversizedError(
                connector_id=self.connector_id,
                action_id=self.action_id,
                total_chars=self.confirmation_preview.total_chars,
                cap_chars=self.confirmation_preview.oversized_cap_chars,
            )

    def verify_integrity(self) -> None:
        """Verify the canonical prepared payload digest before dispatch admission."""
        expected_digest: str = hashlib.sha256(
            canonical_json_bytes(
                value=(
                    self.connector_id,
                    self.action_id,
                    self.canonical_arguments_json,
                    self.wire_plan_json,
                    self.wire_plan_steps,
                    self.confirmation_preview,
                )
            )
        ).hexdigest()
        if not hmac.compare_digest(expected_digest, self.payload_sha256):
            raise ConnectorStaleAuthorizationError("prepared_action_integrity_mismatch")

    @staticmethod
    def validate_dispatch_contract(
        *,
        action_class: ConnectorActionClass,
        arguments: Optional[Mapping[str, object]],
        prepared_action: Optional["PreparedActionDAO"],
    ) -> None:
        """Enforce raw-read arguments versus prepared-action dispatch inputs."""
        if action_class is ConnectorActionClass.MUTATING and prepared_action is None:
            raise ConnectorConfigError("prepared_action_required_for_mutating_action")
        if prepared_action is not None and arguments is not None:
            raise ConnectorConfigError("conflicting_raw_arguments_with_prepared_action")
        if prepared_action is None and arguments is None:
            raise ConnectorConfigError("arguments_required_when_prepared_action_is_none")


class ConnectorActionResultDAO(BaseModel):
    """Adapter action output with explicit asynchronous and partial-write state."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Connector identifier that executed the action.")
    action_id: str = Field(description="Action identifier executed.")
    summary: str = Field(
        max_length=512, description="Action summary to redact before presenting or auditing."
    )
    data: dict[str, object] = Field(
        default_factory=dict, description="Structured action output detached from adapter state."
    )
    write_outcome: Literal["succeeded", "partial", "uncertain"] = Field(
        default="succeeded", description="Truthful write outcome."
    )
    reconciliation_ids: dict[str, str] = Field(
        default_factory=dict, description="Provider IDs useful for partial-write reconciliation."
    )
    warnings: tuple[str, ...] = Field(default=(), description="Safe warnings associated with the action.")
    audit_persisted: bool = Field(default=True, description="Whether the service persisted the audit record.")
    is_async_task: bool = Field(default=False, description="Whether the provider accepted asynchronous work.")

    @model_validator(mode="after")
    def _reject_succeeded_async_task(self) -> "ConnectorActionResultDAO":
        """Keep accepted asynchronous work distinct from completed success."""
        if self.is_async_task and self.write_outcome == "succeeded":
            raise ValueError("Accepted async tasks must use write_outcome='partial' or 'uncertain'")
        return self

    def to_audit_outcome(self) -> AuditOutcome:
        """Map the adapter write outcome to its durable audit outcome."""
        return AuditOutcome(self.write_outcome)


class ConnectionStatusDAO(BaseModel):
    """Safe connection status returned to an operator without credentials."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Connector identifier reported by status.")
    connection_id: Optional[str] = Field(default=None, description="Connection UUID4, when bound.")
    provider_key: str = Field(description="Shared provider key associated with the connector.")
    display_name: Optional[str] = Field(
        default=None, description="Human-readable connector name, when the descriptor is known."
    )
    account_label: Optional[str] = Field(default=None, description="Redacted provider account label.")
    status: Literal["connected", "needs_login", "reauth_required", "not_connected"] = Field(
        description="Safe connection state."
    )
    auth_method: Optional[ConnectorAuthMethod] = Field(
        default=None, description="Connection authentication method."
    )
    granted_scopes: tuple[str, ...] = Field(default=(), description="Granted provider scopes.")
    transport_mode: Optional[ConnectorTransportMode] = Field(
        default=None, description="Binding transport mode."
    )
    expires_at: Optional[datetime] = Field(default=None, description="Aware UTC access-token expiry.")
    is_experimental: bool = Field(default=False, description="Whether the connector is experimental.")
    experimental_enabled: bool = Field(
        default=False, description="Whether the connector's exact enablement flag is enabled."
    )
    blocked_reason: Optional[str] = Field(
        default=None, description="Safe eligibility or decision-block reason."
    )
    warnings: tuple[str, ...] = Field(
        default=(),
        description="Safe, redacted operator warnings from the connect that produced this status.",
    )

    @field_validator("expires_at")
    @classmethod
    def _check_expires_at(cls, value: Optional[datetime]) -> Optional[datetime]:
        """Normalize present connection expiry to UTC."""
        return _require_aware_utc(value=value) if value is not None else None

    def with_warnings(self, *, warnings: tuple[str, ...]) -> "ConnectionStatusDAO":
        """Return this status carrying the operator warnings of the connect that produced it.

        Args:
            warnings (tuple[str, ...]): Safe, redacted warnings.

        Returns:
            ConnectionStatusDAO: A copy with ``warnings`` set.
        """
        return self.model_copy(update={"warnings": warnings})


class EligibilityReportDAO(BaseModel):
    """Pre-database connector eligibility report with typed state and explanation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Connector identifier evaluated for eligibility.")
    provider_key: str = Field(description="Provider key from the pure descriptor.")
    eligible: bool = Field(description="Whether the requested operation may proceed.")
    state: Literal[
        "eligible",
        "disabled_by_default",
        "risk_acknowledgement_required",
        "blocked_on_decision_2",
        "blocked_decision",
    ] = Field(description="Canonical eligibility state.")
    reason: Optional[str] = Field(default=None, description="Safe explanation for ineligibility.")
    blocking_decision_id: Optional[str] = Field(
        default=None, description="Unresolved decision identifier, when blocked."
    )
    required_env_var: Optional[str] = Field(
        default=None, description="Exact environment variable required for eligibility."
    )

    @model_validator(mode="after")
    def _enforce_state_consistency(self) -> "EligibilityReportDAO":
        """Require eligibility state and blocked-decision metadata to agree."""
        if self.eligible != (self.state == "eligible"):
            raise ValueError("eligible must be True iff state == 'eligible'")
        if self.state in {"blocked_on_decision_2", "blocked_decision"} and not self.blocking_decision_id:
            raise ValueError("Blocked states require blocking_decision_id")
        return self

    def ensure_eligible(self) -> None:
        """Raise the typed eligibility error owned by the report state."""
        if self.eligible:
            return
        if self.state in {"blocked_on_decision_2", "blocked_decision"}:
            raise ConnectorBlockedDecisionError(self.reason or self.state)
        raise ConnectorDisabledError(self.reason or self.state)


class DisconnectResultDAO(BaseModel):
    """Observable binding removal, shared-account retention and cleanup result."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Connector identifier requested for removal.")
    binding_removed: bool = Field(description="Whether the requested connector binding was removed.")
    connection_deleted: bool = Field(description="Whether the shared provider connection was deleted.")
    shared_connection_retained: bool = Field(
        description="Whether sibling connectors retain the shared connection."
    )
    remaining_sibling_connectors: tuple[str, ...] = Field(
        default=(), description="Sibling bindings left on a shared connection."
    )
    removed_sibling_connectors: tuple[str, ...] = Field(
        default=(), description="Sibling bindings removed by explicit shared revoke."
    )
    remote_revoked: bool = Field(default=False, description="Whether remote credential revocation completed.")
    local_cleanup_completed: bool = Field(default=True, description="Whether local cleanup completed safely.")
    warnings: tuple[str, ...] = Field(
        default=(), description="Safe cleanup warnings returned to the operator."
    )


class OAuthProviderConfigDAO(BaseModel):
    """Provider-specific OAuth endpoints and client settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    provider_key: str = Field(description="Provider identifier owning this OAuth profile.")
    authorize_url: str = Field(description="HTTPS or local-test authorization endpoint.")
    token_url: str = Field(description="HTTPS or local-test token exchange endpoint.")
    revoke_url: Optional[str] = Field(
        default=None, description="Optional provider token revocation endpoint."
    )
    client_id: str = Field(min_length=1, description="OAuth application client identifier.")
    client_secret: Optional[str] = Field(
        default=None, repr=False, description="OAuth client secret excluded from repr output."
    )
    requires_client_secret: bool = Field(
        default=False, description="Whether token exchange requires a confidential client secret."
    )
    use_pkce: bool = Field(default=True, description="Whether authorization uses PKCE.")
    callback_port: int = Field(
        default=0, ge=0, le=65535, description="Loopback callback port; zero requests an ephemeral port."
    )
    callback_path: str = Field(default="/callback", description="Loopback callback URL path.")
    extra_authorize_params: dict[str, str] = Field(
        default_factory=dict, description="Non-secret provider-specific authorization query parameters."
    )

    @field_validator("authorize_url", "token_url", "revoke_url")
    @classmethod
    def _validate_oauth_url(cls, value: Optional[str]) -> Optional[str]:
        """Require HTTPS or a loopback HTTP test URL without embedded credentials."""
        if value is None:
            return None
        parsed_url = urlparse(value)
        local_http: bool = parsed_url.scheme == "http" and parsed_url.hostname in {"127.0.0.1", "localhost"}
        if (
            (parsed_url.scheme != "https" and not local_http)
            or parsed_url.username
            or parsed_url.password
            or parsed_url.fragment
        ):
            raise ValueError(
                "OAuth URL must be https (or localhost http for tests) without userinfo/fragment"
            )
        return value

    @model_validator(mode="after")
    def _require_secret_when_confidential(self) -> "OAuthProviderConfigDAO":
        """Require the client secret for a confidential OAuth client."""
        if self.requires_client_secret and not self.client_secret:
            raise ValueError("client_secret is required when requires_client_secret=True")
        return self


class OAuthTokenExchangeDAO(BaseModel):
    """Validated OAuth token exchange values before they are mapped to credentials."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    access_token: str = Field(
        min_length=6, repr=False, description="Plaintext access token excluded from repr output."
    )
    refresh_token: Optional[str] = Field(
        default=None, repr=False, description="Plaintext refresh token excluded from repr output."
    )
    token_type: str = Field(default="Bearer", description="OAuth token type.")
    expires_at: Optional[datetime] = Field(default=None, description="Aware UTC token expiry when supplied.")
    granted_scopes: Optional[tuple[str, ...]] = Field(
        default=None, description="Granted scopes, or absent if provider omitted them."
    )

    @field_validator("expires_at")
    @classmethod
    def _check_expires_at(cls, value: Optional[datetime]) -> Optional[datetime]:
        """Normalize a present token expiry to UTC."""
        return _require_aware_utc(value=value) if value is not None else None

    @field_validator("refresh_token")
    @classmethod
    def _check_refresh_token(cls, value: Optional[str]) -> Optional[str]:
        """Require enough characters for redaction when a refresh token is present."""
        if value is not None and len(value) < 6:
            raise ValueError("refresh_token must be at least 6 chars")
        return value


class SessionPromotionJournalDAO(BaseModel):
    """Crash-recovery journal describing relative local session staging and rollback paths."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connection_id: str = Field(description="UUID4 connection whose local session is promoted.")
    provider_key: str = Field(description="Provider key owning the session directory.")
    target_credential_version: int = Field(
        ge=1, description="Credential generation that commits this promotion."
    )
    mode: Literal["fresh", "reconnect"] = Field(
        description="Whether promotion creates or replaces a live session."
    )
    staging_dir: str = Field(description="Relative .staging-UUID4 directory name.")
    rollback_dir: Optional[str] = Field(
        default=None, description="Relative .rollback-UUID4 directory for reconnect mode."
    )
    created_at: datetime = Field(description="Aware UTC journal creation time.")

    @field_validator("connection_id")
    @classmethod
    def _check_connection_id(cls, value: str) -> str:
        """Require canonical UUID4 connection identity."""
        return _validate_uuid4(value=value)

    @field_validator("provider_key")
    @classmethod
    def _check_provider_key(cls, value: str) -> str:
        """Require canonical provider identity."""
        return _ensure_identifier(value=value, field_name="provider_key")

    @field_validator("staging_dir")
    @classmethod
    def _check_staging_dir(cls, value: str) -> str:
        """Restrict staging to one relative generated directory name."""
        if not _STAGING_DIR_RE.fullmatch(value):
            raise ValueError("staging_dir must be a relative .staging-<uuid4> directory name")
        return value

    @field_validator("rollback_dir")
    @classmethod
    def _check_rollback_dir(cls, value: Optional[str]) -> Optional[str]:
        """Restrict rollback to one relative generated directory name."""
        if value is not None and not _ROLLBACK_DIR_RE.fullmatch(value):
            raise ValueError("rollback_dir must be a relative .rollback-<uuid4> directory name")
        return value

    @field_validator("created_at")
    @classmethod
    def _check_utc(cls, value: datetime) -> datetime:
        """Normalize journal creation time to UTC."""
        return _require_aware_utc(value=value)

    @model_validator(mode="after")
    def _check_mode_rollback_pairing(self) -> "SessionPromotionJournalDAO":
        """Require rollback directory presence to agree with the journal mode."""
        if self.mode == "reconnect" and self.rollback_dir is None:
            raise ValueError("reconnect journal requires rollback_dir")
        if self.mode == "fresh" and self.rollback_dir is not None:
            raise ValueError("fresh journal must not set rollback_dir")
        return self
