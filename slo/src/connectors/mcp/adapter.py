"""Generic MCP connector adapter for persisted server bindings."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from urllib.parse import parse_qs, urlsplit

import httpx
from aiohttp import web
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthMetadata, OAuthToken
from pydantic import AnyUrl, BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.auth.browser_host import BrowserHost
from src.auth.oauth_flow import AuthorizationPresentationDAO, AuthorizationResponseParser, OAuthStateError
from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    AuthResultDAO,
    ConfirmationPreviewContentSectionDAO,
    ConfirmationPreviewFieldDAO,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorTransportMode,
    OAuthTokenExchangeDAO,
    PreparedActionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
    canonical_json_bytes,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorError,
    ConnectorReauthRequiredError,
    ConnectorSecurityError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
    UnknownConnectorActionError,
)
from src.connectors.mcp.client import McpConnectorClient, McpServerConfigDAO
from src.connectors.mcp.oauth_storage import SqliteMcpTokenStorage
from src.connectors.mcp.tool_schema_policy import McpSkippedToolDAO, McpToolSchemaPolicy
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.redactor import SecretRedactor

McpAuthMode = Literal["none", "api_token", "oauth_mcp"]

_LOGGER: logging.Logger = logging.getLogger(__name__)
_MCP_CLIENT_INFO_KEY: str = "mcp_client_info_json"
_MCP_OAUTH_TOKENS_KEY: str = "mcp_oauth_tokens_json"
_MAX_PREVIEW_CHARS: int = 65_536
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


class McpBindingConfigDAO(BaseModel):
    """Persist one MCP server's non-secret identity, transport and action policy metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connector_id: str = Field(description="Canonical connector identifier for this MCP server.")
    display_name: str = Field(min_length=1, description="Operator-facing name for the MCP server.")
    server: McpServerConfigDAO = Field(description="Secret-free stdio or HTTP server configuration.")
    auth_mode: McpAuthMode = Field(
        default="none", description="Authentication mode selected for this MCP server."
    )
    read_only_upstream_tools: tuple[str, ...] = Field(
        default=(), description="Exact upstream tool names declared read-only by the operator."
    )
    canonical_name_map: dict[str, str] = Field(
        default_factory=dict, description="Explicit upstream-to-canonical Slo action-name mapping."
    )
    accepted_scope_sets_by_action: dict[str, tuple[tuple[str, ...], ...]] = Field(
        default_factory=dict, description="Alternative granted scope sets required by canonical action ID."
    )

    @model_validator(mode="after")
    def _validate_connector_identity(self) -> "McpBindingConfigDAO":
        """Require valid connector identity and safe persisted endpoint configuration."""
        from src.connectors.dao import _ensure_identifier

        try:
            _ensure_identifier(value=self.connector_id, field_name="connector_id")
        except ValueError:
            raise ConnectorConfigError("invalid_mcp_connector_id") from None
        return self

    @classmethod
    def for_http_server(
        cls,
        *,
        connector_id: str,
        display_name: str,
        url: str,
        auth_mode: McpAuthMode,
        read_only_upstream_tools: tuple[str, ...] = (),
        canonical_name_map: Optional[dict[str, str]] = None,
        accepted_scope_sets_by_action: Optional[dict[str, tuple[tuple[str, ...], ...]]] = None,
    ) -> "McpBindingConfigDAO":
        """Build the config of a *new* HTTP server: the single owner of the HTTP config recipe.

        The OAuth callback port is ephemeral (``oauth_redirect_port=0``) so parallel logins never collide.
        Never use this for a server that is already saved; those start from their stored config and switch
        auth mode with ``with_auth_mode``.

        Args:
            connector_id (str): Canonical connector id.
            display_name (str): Operator-facing name.
            url (str): MCP resource URL; HTTPS, or loopback HTTP.
            auth_mode (McpAuthMode): Authentication mode for the new server.
            read_only_upstream_tools (tuple[str, ...]): Upstream tools declared read-only.
            canonical_name_map (Optional[dict[str, str]]): Upstream-to-canonical action names.
            accepted_scope_sets_by_action (Optional[dict[str, tuple[tuple[str, ...], ...]]]): Scope sets
                by canonical action id.

        Returns:
            McpBindingConfigDAO: A fully validated config.

        Raises:
            ConnectorSecurityError: ``secret_in_mcp_server_config`` (unsafe URL).
            ConnectorConfigError: ``invalid_mcp_connector_id``.
            pydantic.ValidationError: Malformed fields.
        """
        return cls(
            connector_id=connector_id,
            display_name=display_name,
            server=McpServerConfigDAO(transport_mode="mcp_http", url=url, oauth_redirect_port=0),
            auth_mode=auth_mode,
            read_only_upstream_tools=read_only_upstream_tools,
            canonical_name_map=canonical_name_map or {},
            accepted_scope_sets_by_action=accepted_scope_sets_by_action or {},
        )

    def with_auth_mode(self, *, auth_mode: McpAuthMode) -> "McpBindingConfigDAO":
        """Return this config with only ``auth_mode`` replaced.

        Built through the validating constructor (``model_validate`` of this config's JSON dump with
        ``auth_mode`` overridden), never ``model_copy``, so every validator runs again. Keeps the connector
        id, display name, server (URL, OAuth callback port, timeouts), read-only tools, name map and
        scope sets.

        Args:
            auth_mode (McpAuthMode): The new authentication mode.

        Returns:
            McpBindingConfigDAO: A new validated config.

        Raises:
            pydantic.ValidationError: The stored config is no longer valid.
            ConnectorConfigError: ``invalid_mcp_connector_id`` (not a ValueError, so pydantic does not wrap it).
            ConnectorSecurityError: ``secret_in_mcp_server_config`` (same reason).
        """
        return McpBindingConfigDAO.model_validate({**self.model_dump(mode="json"), "auth_mode": auth_mode})

    @property
    def requested_oauth_scope(self) -> Optional[str]:
        """Return every configured action scope as one OAuth scope request, or None when unscoped."""
        scopes: set[str] = {
            scope
            for scope_sets in self.accepted_scope_sets_by_action.values()
            for scope_set in scope_sets
            for scope in scope_set
        }
        return " ".join(sorted(scopes)) or None


class McpOAuthGrantDAO(BaseModel):
    """Carry one provisional MCP OAuth grant from the SDK buffer into the uncommitted auth result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    credential: ProviderCredentialDAO = Field(
        description="Access/refresh tokens plus DCR and issuer metadata."
    )
    granted_scopes: tuple[str, ...] = Field(description="Sorted unique scopes granted by the issuer.")
    expires_at: Optional[datetime] = Field(description="Aware UTC access-token expiry, when issued.")


class McpOAuthRefreshClientDAO(BaseModel):
    """Hold the committed DCR client and issuer-validated token endpoint needed for refresh.

    Persisted as flat ``extra_secrets`` scalars, never as JSON documents: the foundation redactor
    registers every decoded JSON leaf as a secret, so public OAuth metadata words (``code``,
    ``none``, grant types, issuer origin) would otherwise corrupt cached schemas and results.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    client_id: str = Field(min_length=1, description="Dynamically registered OAuth client identifier.")
    client_secret: Optional[str] = Field(default=None, description="Registered client secret, when issued.")
    uses_basic_auth: bool = Field(
        default=False, description="Whether the client authenticates with HTTP Basic (client_secret_basic)."
    )
    token_endpoint: str = Field(min_length=1, description="Token endpoint validated against the SDK issuer.")

    @classmethod
    def from_extra_secrets(cls, *, extra_secrets: Mapping[str, str]) -> "McpOAuthRefreshClientDAO":
        """Read the committed refresh client, or require reauthentication when it is absent.

        Raises:
            ConnectorReauthRequiredError: The credential carries no usable refresh client.
        """
        try:
            return cls(
                client_id=extra_secrets["mcp_oauth_client_id"],
                client_secret=extra_secrets.get("mcp_oauth_client_secret"),
                uses_basic_auth=extra_secrets.get("mcp_oauth_client_auth") == "client_secret_basic",
                token_endpoint=extra_secrets["mcp_oauth_token_endpoint"],
            )
        except (KeyError, ValidationError):
            raise ConnectorReauthRequiredError("mcp_oauth_client_info_missing") from None

    def to_extra_secrets(self) -> dict[str, str]:
        """Serialize to flat credential scalars that are safe to register as redaction secrets."""
        extra_secrets: dict[str, str] = {
            "mcp_oauth_client_id": self.client_id,
            "mcp_oauth_token_endpoint": self.token_endpoint,
        }
        if self.client_secret:
            extra_secrets["mcp_oauth_client_secret"] = self.client_secret
        if self.uses_basic_auth:
            extra_secrets["mcp_oauth_client_auth"] = "client_secret_basic"
        return extra_secrets

    def build_refresh_request(
        self, *, refresh_token: str, resource_url: Optional[str]
    ) -> "McpRefreshRequestDAO":
        """Build one refresh-grant form authenticated per the registered client method."""
        form_data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.client_id,
        }
        if resource_url:
            form_data["resource"] = resource_url
        if self.client_secret and not self.uses_basic_auth:
            form_data["client_secret"] = self.client_secret
        return McpRefreshRequestDAO(
            form_data=form_data,
            basic_auth_secret=self.client_secret if self.uses_basic_auth else None,
        )


class McpRefreshRequestDAO(BaseModel):
    """Describe one refresh-token POST body and optional HTTP Basic client secret."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    form_data: dict[str, str] = Field(description="application/x-www-form-urlencoded refresh-grant fields.")
    basic_auth_secret: Optional[str] = Field(
        description="Client secret for HTTP Basic, when that method applies."
    )


class McpDiscoveryDAO(BaseModel):
    """What one provisional discovery found: the accepted actions and the skipped tools."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    action_specs: tuple[ConnectorActionSpecDAO, ...] = Field(description="Accepted, sanitized action specs.")
    skipped_tools: tuple[McpSkippedToolDAO, ...] = Field(
        description="Tools left out because their input schema is unusable."
    )


class GenericMcpConnectorAdapter:
    """Compose MCP authentication, discovery and action dispatch for one persisted server binding.

    Runtime operations trust only the admitted execution context: actions come from the committed
    ``context.binding.cached_actions`` snapshot and settings must equal the configured binding.
    Each operation owns, and closes, its own MCP transport.
    """

    def __init__(self) -> None:
        """Create an inert adapter; persisted configuration is supplied after reconstruction."""
        self._binding_config: Optional[McpBindingConfigDAO] = None
        self._authenticated_actions: tuple[ConnectorActionSpecDAO, ...] = ()
        self._refresh_lock: asyncio.Lock = asyncio.Lock()

    def configure_from_binding(self, *, binding_config: McpBindingConfigDAO) -> None:
        """Attach validated persisted settings before registry descriptor validation.

        Args:
            binding_config (McpBindingConfigDAO): Non-secret settings read from the binding.
        """
        self._binding_config = binding_config
        self._authenticated_actions = ()

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Describe the configured MCP server and supported credential admission modes."""
        binding_config: McpBindingConfigDAO = self._require_binding_config()
        return ConnectorDescriptorDAO(
            connector_id=binding_config.connector_id,
            display_name=binding_config.display_name,
            provider_key=binding_config.connector_id,
            supported_auth_methods=(
                ConnectorAuthMethod.API_TOKEN,
                ConnectorAuthMethod.OAUTH_MCP,
                ConnectorAuthMethod.NONE,
            ),
            default_transport_mode=ConnectorTransportMode(binding_config.server.transport_mode),
        )

    def tool_input_schema_policy(self) -> McpToolSchemaPolicy:
        """Return the MCP input-schema policy that applies to every tool this adapter discovers."""
        return McpToolSchemaPolicy()

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Return declarations discovered by this instance's ``authenticate()``, else none.

        Runtime dispatch never consults this; it reads the committed binding snapshot instead.
        """
        return self._authenticated_actions

    async def discover_actions(
        self, *, context: ConnectorExecutionContextDAO
    ) -> tuple[ConnectorActionSpecDAO, ...]:
        """Rediscover the connected MCP server's sanitized action declarations without caching them.

        Args:
            context (ConnectorExecutionContextDAO): Admitted connection and credentials.

        Returns:
            tuple[ConnectorActionSpecDAO, ...]: Bounded, canonical action declarations for the service
                to validate and publish.

        Raises:
            ConnectorConfigError: The peer advertises unsupported schemas or duplicate names.
            ConnectorReauthRequiredError: The resource rejects the admitted token.
            ConnectorStaleAuthorizationError: The context's binding settings differ from this adapter's.
            ConnectorTransportError: The peer is unavailable or its transport fails to close cleanly.
        """
        binding_config: McpBindingConfigDAO = self._binding_config_for(context=context)
        mcp_client: McpConnectorClient = self._build_client(binding_config=binding_config, context=context)
        try:
            action_specs: tuple[ConnectorActionSpecDAO, ...] = await mcp_client.list_actions(
                credential_version=context.credential.credential_version,
                access_token=self._access_token(binding_config=binding_config, context=context),
                canonical_name_map=binding_config.canonical_name_map,
                read_only_upstream_tools=binding_config.read_only_upstream_tools,
                accepted_scope_sets_by_action=binding_config.accepted_scope_sets_by_action,
            )
        except BaseException:
            await self._close_client(client=mcp_client)
            raise
        if not await self._close_client(client=mcp_client):
            raise ConnectorTransportError("mcp_transport_cleanup_failed")
        return action_specs

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Authenticate provisionally, discover tools, then return uncommitted credentials.

        Nothing is written to disk: OAuth SDK state lives in an operation-owned memory buffer that the
        returned credential carries to ConnectorService for its single atomic commit.

        Args:
            request (AdapterAuthRequestDAO): Connector identity, requested scopes and config.
            callbacks (AuthCallbacksProtocol): Operator prompts and authorization presentation.

        Returns:
            AuthResultDAO: Credential, grants, discovered actions and secret-free persisted binding config.

        Raises:
            ConnectorAuthError: Authorization is denied or the callback does not match its attempt.
            ConnectorConfigError: MCP discovery or OAuth response data violates its contract.
            ConnectorSecurityError: Unauthenticated stdio MCP is requested, or a token is unusable.
            ConnectorTransportError: The configured MCP server or auth endpoint fails.
            asyncio.CancelledError: Authentication cancellation propagates without persistence.
        """
        binding_config: McpBindingConfigDAO = self._config_from_auth_request(request=request)
        self._ensure_admittable_auth_mode(binding_config=binding_config)
        secret_redactor: SecretRedactor = SecretRedactor()
        with secret_redactor.activate(), self._redacted_mcp_sdk_logs(secret_redactor=secret_redactor):
            if binding_config.auth_mode == "none":
                return await self._authenticate_without_credential(
                    binding_config=binding_config, secret_redactor=secret_redactor
                )
            if binding_config.auth_mode == "api_token":
                return await self._authenticate_with_api_token(
                    binding_config=binding_config, callbacks=callbacks, secret_redactor=secret_redactor
                )
            return await self._authenticate_with_oauth(
                binding_config=binding_config, callbacks=callbacks, secret_redactor=secret_redactor
            )

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Exchange an admitted MCP OAuth refresh token once for ConnectorTokenRefresher CAS publication.

        Args:
            context (ConnectorExecutionContextDAO): Current admitted credential and connection.

        Returns:
            RefreshResultDAO: A next credential generation for atomic foundation publication.

        Raises:
            ConnectorReauthRequiredError: No refresh token or client data exists, or the issuer rejects it.
            ConnectorSecurityError: The stored token endpoint is not bound to the validated issuer.
            ConnectorTransportError: The issuer cannot be reached or returns a failed exchange.
            ConnectorConfigError: The token response violates the validated OAuth DAO.
        """
        async with self._refresh_lock:
            binding_config: McpBindingConfigDAO = self._binding_config_for(context=context)
            if context.credential.refresh_token is None:
                raise ConnectorReauthRequiredError("mcp_refresh_token_missing")
            refresh_client: McpOAuthRefreshClientDAO = McpOAuthRefreshClientDAO.from_extra_secrets(
                extra_secrets=context.credential.extra_secrets
            )
            self._ensure_trusted_refresh_endpoint(
                token_endpoint=refresh_client.token_endpoint, resource_url=binding_config.server.url or ""
            )
            redactor: SecretRedactor = SecretRedactor(credentials=(context.credential,))
            with redactor.activate():
                token_response: dict[str, object] = await self._post_refresh_grant(
                    binding_config=binding_config,
                    refresh_client=refresh_client,
                    refresh_token=context.credential.refresh_token,
                )
                for token_field in ("access_token", "refresh_token"):
                    redactor.register_secret(value=str(token_response.get(token_field) or ""))
                exchange: OAuthTokenExchangeDAO = self._parse_refresh_exchange(token_response=token_response)
            return RefreshResultDAO(
                credential=ProviderCredentialDAO(
                    credential_version=context.credential.credential_version + 1,
                    access_token=exchange.access_token,
                    refresh_token=exchange.refresh_token or context.credential.refresh_token,
                    token_type=exchange.token_type,
                    extra_secrets=self._durable_extra_secrets(extra_secrets=context.credential.extra_secrets),
                ),
                expires_at=exchange.expires_at,
                granted_scopes=exchange.granted_scopes,
            )

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Decline remote revocation because generic MCP servers define no common revoke endpoint."""
        raise ConnectorConfigError("mcp_remote_revoke_not_supported")

    async def prepare_action(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Mapping[str, object],
    ) -> AdapterPreparedActionDAO:
        """Freeze one upstream MCP call and a complete safe target/body preview.

        Args:
            context (ConnectorExecutionContextDAO): Connected server binding and credential.
            action_id (str): Canonical action ID from the committed cached discovery.
            arguments (Mapping[str, object]): Tool arguments already validated by the tool factory.

        Returns:
            AdapterPreparedActionDAO: Canonical arguments, one-call wire plan and preview.

        Raises:
            UnknownConnectorActionError: The committed binding snapshot has no such canonical action.
            ConnectorConfigError: Arguments cannot be represented as finite canonical JSON.
            ConnectorStaleAuthorizationError: The context's binding settings differ from this adapter's.
        """
        binding_config: McpBindingConfigDAO = self._binding_config_for(context=context)
        action_spec: ConnectorActionSpecDAO = self._find_action_spec(context=context, action_id=action_id)
        input_arguments: dict[str, object] = dict(arguments)
        upstream_tool_name: str = action_spec.upstream_tool_name or action_spec.action_id
        server_target: str = self._preview_target(binding_config=binding_config)
        content_text: str = json.dumps(input_arguments, ensure_ascii=False, indent=2, sort_keys=True)
        content_bytes: bytes = content_text.encode("utf-8")
        preview_text: str = f"{server_target}{upstream_tool_name}{content_text}"
        return AdapterPreparedActionDAO(
            connector_id=context.binding.connector_id,
            action_id=action_id,
            canonical_arguments_json=canonical_json_bytes(value=input_arguments).decode("utf-8"),
            wire_plan_json=canonical_json_bytes(
                value={"upstream_tool_name": upstream_tool_name, "arguments": input_arguments}
            ).decode("utf-8"),
            audit_summary_redacted=f"MCP action {action_id}",
            confirmation_preview=ActionConfirmationPreviewDAO(
                headline=f"{binding_config.display_name}: {action_id}",
                target_fields=(
                    ConfirmationPreviewFieldDAO(label="MCP server", value=server_target),
                    ConfirmationPreviewFieldDAO(label="Upstream tool", value=upstream_tool_name),
                ),
                content_sections=(
                    ConfirmationPreviewContentSectionDAO(
                        title="Arguments",
                        content=content_text,
                        content_format="json",
                        char_count=len(content_text),
                        byte_count=len(content_bytes),
                        content_sha256=hashlib.sha256(content_bytes).hexdigest(),
                    ),
                ),
                total_chars=len(preview_text),
                total_bytes=len(preview_text.encode("utf-8")),
                is_oversized=len(preview_text) > _MAX_PREVIEW_CHARS,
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
        """Dispatch a raw read or one previously approved immutable MCP call.

        Args:
            context (ConnectorExecutionContextDAO): Admitted credential plus per-call recovery handles.
            action_id (str): Canonical MCP action identifier.
            arguments (Optional[Mapping[str, object]]): Raw READ+ALLOW arguments. Defaults to None.
            prepared_action (Optional[PreparedActionDAO]): Finalized mutation/confirmed-read plan. Defaults to None.

        Returns:
            ConnectorActionResultDAO: Redacted server result for this connector/action, any partial task
                handle, and ``mcp_transport_cleanup_failed`` when the call succeeded but teardown did not.

        Raises:
            UnknownConnectorActionError: The committed binding snapshot has no such canonical action.
            ConnectorConfigError: Dispatch arguments or frozen plan do not match the action.
            ConnectorStaleAuthorizationError: The context's binding settings differ from this adapter's.
            ConnectorReauthRequiredError: Runtime HTTP returns 401 or explicit reauthentication code.
            ConnectorUncertainWriteError: The mutation result cannot be trusted after dispatch.
            ConnectorTransportError: The MCP server fails or returns an unclassified error.
            asyncio.CancelledError: Cancellation is propagated without retry.
        """
        binding_config: McpBindingConfigDAO = self._binding_config_for(context=context)
        action_spec: ConnectorActionSpecDAO = self._find_action_spec(context=context, action_id=action_id)
        PreparedActionDAO.validate_dispatch_contract(
            action_class=action_spec.action_class,
            arguments=arguments,
            prepared_action=prepared_action,
        )
        upstream_tool_name, wire_arguments = self._wire_call(
            context=context,
            action_spec=action_spec,
            arguments=arguments,
            prepared_action=prepared_action,
        )
        mcp_client: McpConnectorClient = self._build_client(binding_config=binding_config, context=context)
        try:
            action_result: ConnectorActionResultDAO = await mcp_client.call_tool(
                credential_version=context.credential.credential_version,
                access_token=self._access_token(binding_config=binding_config, context=context),
                upstream_tool_name=upstream_tool_name,
                arguments=wire_arguments,
                action_class=action_spec.action_class,
                timeout_seconds=binding_config.server.timeout_seconds,
                reconciliation_ids=context.reconciliation_ids,
            )
        except BaseException:
            await self._close_client(client=mcp_client)
            raise
        cleanup_warnings: tuple[str, ...] = (
            () if await self._close_client(client=mcp_client) else ("mcp_transport_cleanup_failed",)
        )
        return action_result.model_copy(
            update={
                "connector_id": context.binding.connector_id,
                "action_id": action_id,
                "warnings": (*action_result.warnings, *cleanup_warnings),
            }
        )

    async def close(self) -> None:
        """Remain inert between calls; each operation owns and closes its MCP transport."""
        return None

    async def _authenticate_with_api_token(
        self,
        *,
        binding_config: McpBindingConfigDAO,
        callbacks: AuthCallbacksProtocol,
        secret_redactor: SecretRedactor,
    ) -> AuthResultDAO:
        """Prompt once for an API token, prove it by discovery, and return it uncommitted.

        Raises:
            ConnectorSecurityError: ``mcp_api_token_invalid`` (token under 6 characters, before any request).
            ConnectorAuthError: ``mcp_api_token_rejected`` (the server answered 401 or a plain 403; raised
                ``from None`` so no cause can carry the token). Scope, transport and discovery errors pass
                through unchanged.
        """
        access_token: str = await callbacks.prompt_secret(
            prompt_label="MCP API token", field_name="api_token"
        )
        secret_redactor.register_secret(value=access_token)
        if len(access_token) < 6:
            raise ConnectorSecurityError("mcp_api_token_invalid")
        try:
            discovery: McpDiscoveryDAO = await self._discover_provisionally(
                binding_config=binding_config,
                access_token=access_token,
                oauth_provider=None,
                secret_redactor=secret_redactor,
            )
        except ConnectorReauthRequiredError as error:
            if error.error_code != "mcp_http_401":
                raise
            raise ConnectorAuthError("mcp_api_token_rejected") from None
        except ConnectorTransportError as error:
            if error.error_code != "mcp_http_forbidden":
                raise
            raise ConnectorAuthError("mcp_api_token_rejected") from None
        return self._build_auth_result(
            binding_config=binding_config,
            auth_method=ConnectorAuthMethod.API_TOKEN,
            credential=ProviderCredentialDAO(access_token=access_token),
            granted_scopes=(),
            expires_at=None,
            discovery=discovery,
        )

    async def _authenticate_without_credential(
        self, *, binding_config: McpBindingConfigDAO, secret_redactor: SecretRedactor
    ) -> AuthResultDAO:
        """List tools with no Authorization header and return an empty credential uncommitted.

        A server that answers ``401`` raises ``ConnectorReauthRequiredError("mcp_http_401")`` from discovery;
        nothing is written either way.
        """
        discovery: McpDiscoveryDAO = await self._discover_provisionally(
            binding_config=binding_config,
            access_token=None,
            oauth_provider=None,
            secret_redactor=secret_redactor,
        )
        return self._build_auth_result(
            binding_config=binding_config,
            auth_method=ConnectorAuthMethod.NONE,
            credential=ProviderCredentialDAO.empty(credential_version=1),
            granted_scopes=(),
            expires_at=None,
            discovery=discovery,
        )

    async def _authenticate_with_oauth(
        self,
        *,
        binding_config: McpBindingConfigDAO,
        callbacks: AuthCallbacksProtocol,
        secret_redactor: SecretRedactor,
    ) -> AuthResultDAO:
        """Run provisional SDK OAuth 2.1 DCR + PKCE during discovery and return the captured grant."""
        authorization: _McpOAuthAuthorization = _McpOAuthAuthorization(
            binding_config=binding_config,
            callbacks=callbacks,
            browser_host=BrowserHost.current(),
            secret_redactor=secret_redactor,
        )
        try:
            oauth_provider: OAuthClientProvider = await authorization.start()
            discovery: McpDiscoveryDAO = await self._discover_provisionally(
                binding_config=binding_config,
                access_token=None,
                oauth_provider=oauth_provider,
                secret_redactor=secret_redactor,
            )
            oauth_grant: McpOAuthGrantDAO = authorization.build_grant()
        finally:
            await authorization.close()
        return self._build_auth_result(
            binding_config=binding_config,
            auth_method=ConnectorAuthMethod.OAUTH_MCP,
            credential=oauth_grant.credential,
            granted_scopes=oauth_grant.granted_scopes,
            expires_at=oauth_grant.expires_at,
            discovery=discovery,
        )

    async def _discover_provisionally(
        self,
        *,
        binding_config: McpBindingConfigDAO,
        access_token: Optional[str],
        oauth_provider: Optional[OAuthClientProvider],
        secret_redactor: SecretRedactor,
    ) -> McpDiscoveryDAO:
        """Discover through one provisional transport and require it to close cleanly."""
        mcp_client: McpConnectorClient = McpConnectorClient(
            config=binding_config.server, secret_redactor=secret_redactor
        )
        try:
            action_specs: tuple[ConnectorActionSpecDAO, ...] = await mcp_client.list_actions(
                credential_version=1,
                access_token=access_token,
                canonical_name_map=binding_config.canonical_name_map,
                read_only_upstream_tools=binding_config.read_only_upstream_tools,
                accepted_scope_sets_by_action=binding_config.accepted_scope_sets_by_action,
                auth=oauth_provider,
            )
        except (asyncio.CancelledError, ConnectorError):
            await self._close_client(client=mcp_client)
            raise
        except Exception:
            await self._close_client(client=mcp_client)
            raise ConnectorTransportError("mcp_authentication_failed") from None
        if not await self._close_client(client=mcp_client):
            raise ConnectorTransportError("mcp_transport_cleanup_failed")
        return McpDiscoveryDAO(action_specs=action_specs, skipped_tools=mcp_client.skipped_tools)

    def _build_auth_result(
        self,
        *,
        binding_config: McpBindingConfigDAO,
        auth_method: ConnectorAuthMethod,
        credential: ProviderCredentialDAO,
        granted_scopes: tuple[str, ...],
        expires_at: Optional[datetime],
        discovery: McpDiscoveryDAO,
    ) -> AuthResultDAO:
        """Retain the authenticated declarations for ``actions()`` and build the uncommitted result.

        Skipped tools become the result's operator warnings.
        """
        self._authenticated_actions = discovery.action_specs
        return AuthResultDAO(
            account_label=binding_config.display_name,
            account_subject=None,
            auth_method=auth_method,
            transport_mode=ConnectorTransportMode(binding_config.server.transport_mode),
            granted_scopes=granted_scopes,
            expires_at=expires_at,
            credential=credential,
            config=binding_config.model_dump(mode="json"),
            discovered_actions=discovery.action_specs,
            warnings=tuple(skipped_tool.warning_text() for skipped_tool in discovery.skipped_tools),
        )

    @staticmethod
    def _ensure_admittable_auth_mode(*, binding_config: McpBindingConfigDAO) -> None:
        """Reject unauthenticated stdio MCP before any I/O; unauthenticated HTTP is admitted."""
        if binding_config.auth_mode == "none" and binding_config.server.transport_mode == "mcp_stdio":
            raise ConnectorSecurityError("mcp_unauthenticated_model_contract_pending")

    @staticmethod
    @contextmanager
    def _redacted_mcp_sdk_logs(*, secret_redactor: SecretRedactor) -> Iterator[None]:
        """Scrub MCP SDK logger records (OAuth tracebacks included) for one provisional attempt."""
        sdk_loggers: tuple[logging.Logger, ...] = tuple(
            logging.getLogger(logger_name)
            for logger_name in sorted(
                {"mcp", "mcp.client.auth", "mcp.client.auth.oauth2", "mcp.client.streamable_http"}
                | {
                    name
                    for name, logger in logging.Logger.manager.loggerDict.items()
                    if isinstance(logger, logging.Logger) and name.startswith("mcp.")
                }
            )
        )
        log_filters: tuple[logging.Filter, ...] = tuple(secret_redactor.log_filter() for _ in sdk_loggers)
        for sdk_logger, log_filter in zip(sdk_loggers, log_filters):
            sdk_logger.addFilter(log_filter)
        try:
            yield
        finally:
            for sdk_logger, log_filter in zip(sdk_loggers, log_filters):
                sdk_logger.removeFilter(log_filter)

    def _config_from_auth_request(self, *, request: AdapterAuthRequestDAO) -> McpBindingConfigDAO:
        """Validate the supplied connection configuration and bind it to the requested ID."""
        try:
            binding_config: McpBindingConfigDAO = McpBindingConfigDAO.model_validate(request.config)
        except (ValidationError, TypeError, ValueError):
            raise ConnectorConfigError("mcp_binding_config_invalid") from None
        if binding_config.connector_id != request.connector_id:
            raise ConnectorConfigError("mcp_binding_connector_mismatch")
        self.configure_from_binding(binding_config=binding_config)
        return binding_config

    def _binding_config_for(self, *, context: ConnectorExecutionContextDAO) -> McpBindingConfigDAO:
        """Return the configured settings only if the admitted binding still carries exactly them."""
        binding_config: McpBindingConfigDAO = self._require_binding_config()
        try:
            context_config: McpBindingConfigDAO = McpBindingConfigDAO.model_validate(context.binding.config)
        except (ValidationError, TypeError, ValueError):
            raise ConnectorConfigError("mcp_binding_config_invalid") from None
        if context_config != binding_config or context.binding.connector_id != binding_config.connector_id:
            raise ConnectorStaleAuthorizationError("mcp_binding_config_changed")
        return binding_config

    @staticmethod
    def _build_client(
        *, binding_config: McpBindingConfigDAO, context: ConnectorExecutionContextDAO
    ) -> McpConnectorClient:
        """Build one operation-owned MCP client from persisted server settings and credential facts."""
        return McpConnectorClient(
            config=binding_config.server,
            secret_redactor=SecretRedactor(credentials=(context.credential,)),
        )

    @staticmethod
    async def _close_client(*, client: McpConnectorClient) -> bool:
        """Close an operation's client; report (never raise) a typed cleanup failure to the caller."""
        try:
            await client.close()
        except ConnectorTransportError as error:
            _LOGGER.warning("mcp_transport_cleanup_failed", extra={"error_code": error.error_code})
            return False
        return True

    @staticmethod
    def _find_action_spec(*, context: ConnectorExecutionContextDAO, action_id: str) -> ConnectorActionSpecDAO:
        """Find the action in the admitted binding's committed snapshot or reject the canonical ID."""
        action_spec: Optional[ConnectorActionSpecDAO] = next(
            (
                cached_action
                for cached_action in context.binding.cached_actions
                if cached_action.action_id == action_id
            ),
            None,
        )
        if action_spec is None:
            raise UnknownConnectorActionError("unknown_mcp_action")
        return action_spec

    @staticmethod
    def _wire_call(
        *,
        context: ConnectorExecutionContextDAO,
        action_spec: ConnectorActionSpecDAO,
        arguments: Optional[Mapping[str, object]],
        prepared_action: Optional[PreparedActionDAO],
    ) -> tuple[str, dict[str, object]]:
        """Return the exact upstream name and wire arguments: raw READ input or the frozen plan."""
        upstream_tool_name: str = action_spec.upstream_tool_name or action_spec.action_id
        if prepared_action is None:
            return upstream_tool_name, dict(arguments or {})
        if (
            prepared_action.connector_id != context.binding.connector_id
            or prepared_action.action_id != action_spec.action_id
        ):
            raise ConnectorConfigError("mcp_prepared_action_mismatch")
        prepared_action.verify_integrity()
        wire_plan: object = json.loads(prepared_action.wire_plan_json)
        if not isinstance(wire_plan, dict):
            raise ConnectorConfigError("mcp_prepared_action_mismatch")
        planned_tool_name: object = wire_plan.get("upstream_tool_name")
        planned_arguments: object = wire_plan.get("arguments")
        if planned_tool_name != upstream_tool_name or not isinstance(planned_arguments, dict):
            raise ConnectorConfigError("mcp_prepared_action_mismatch")
        return upstream_tool_name, planned_arguments

    @staticmethod
    def _preview_target(*, binding_config: McpBindingConfigDAO) -> str:
        """Return a credential-free endpoint description for complete confirmation previews."""
        if binding_config.server.transport_mode == "mcp_http":
            return binding_config.server.url or "MCP HTTP server"
        return binding_config.server.command or "MCP stdio server"

    @staticmethod
    def _access_token(
        *, binding_config: McpBindingConfigDAO, context: ConnectorExecutionContextDAO
    ) -> Optional[str]:
        """Return an admitted bearer token only for HTTP transports."""
        if binding_config.server.transport_mode == "mcp_stdio":
            return None
        return context.credential.access_token

    def _require_binding_config(self) -> McpBindingConfigDAO:
        """Reject adapter operations before a persisted binding has configured the instance."""
        if self._binding_config is None:
            raise ConnectorConfigError("mcp_binding_not_configured")
        return self._binding_config

    @staticmethod
    def _ensure_trusted_refresh_endpoint(*, token_endpoint: str, resource_url: str) -> None:
        """Refuse a stored token endpoint that is neither HTTPS nor a loopback test endpoint.

        Issuer binding was enforced when the endpoint was captured; this re-check guards the stored
        value so refresh never sends a refresh token over plaintext to a non-loopback host.

        Raises:
            ConnectorSecurityError: The endpoint is plaintext non-loopback or embeds credentials.
        """
        endpoint = urlsplit(token_endpoint)
        resource = urlsplit(resource_url)
        is_loopback_http: bool = (
            endpoint.scheme == resource.scheme == "http"
            and endpoint.hostname in _LOOPBACK_HOSTS
            and resource.hostname == endpoint.hostname
        )
        if endpoint.username or endpoint.password or endpoint.fragment or not endpoint.hostname:
            raise ConnectorSecurityError("mcp_oauth_token_endpoint_untrusted")
        if endpoint.scheme != "https" and not is_loopback_http:
            raise ConnectorSecurityError("mcp_oauth_token_endpoint_untrusted")

    @staticmethod
    def _is_issuer_bound_endpoint(*, endpoint_url: str, issuer_url: str, resource_url: str) -> bool:
        """Accept a token endpoint on the validated issuer's host over HTTPS, or loopback HTTP in tests."""
        endpoint = urlsplit(endpoint_url)
        issuer = urlsplit(issuer_url)
        if endpoint.hostname != issuer.hostname or endpoint.scheme != issuer.scheme:
            return False
        try:
            GenericMcpConnectorAdapter._ensure_trusted_refresh_endpoint(
                token_endpoint=endpoint_url, resource_url=resource_url
            )
        except ConnectorSecurityError:
            return False
        return True

    async def _post_refresh_grant(
        self,
        *,
        binding_config: McpBindingConfigDAO,
        refresh_client: McpOAuthRefreshClientDAO,
        refresh_token: str,
    ) -> dict[str, object]:
        """POST one ``refresh_token`` grant, never following redirects, and return its JSON body."""
        refresh_request: McpRefreshRequestDAO = refresh_client.build_refresh_request(
            refresh_token=refresh_token, resource_url=binding_config.server.url
        )
        basic_auth: Optional[httpx.BasicAuth] = (
            httpx.BasicAuth(username=refresh_client.client_id, password=refresh_request.basic_auth_secret)
            if refresh_request.basic_auth_secret is not None
            else None
        )
        try:
            async with httpx.AsyncClient(timeout=binding_config.server.timeout_seconds) as http_client:
                response: httpx.Response = await http_client.post(
                    url=refresh_client.token_endpoint,
                    data=refresh_request.form_data,
                    auth=basic_auth or httpx.USE_CLIENT_DEFAULT,
                    follow_redirects=False,
                )
        except httpx.HTTPError:
            raise ConnectorTransportError("mcp_refresh_transport_error") from None
        if response.status_code in {400, 401}:
            raise ConnectorReauthRequiredError("mcp_refresh_rejected")
        if not 200 <= response.status_code < 300:
            raise ConnectorTransportError("mcp_refresh_transport_error")
        try:
            response_json: object = response.json()
        except ValueError:
            raise ConnectorConfigError("mcp_refresh_response_invalid") from None
        if not isinstance(response_json, dict):
            raise ConnectorConfigError("mcp_refresh_response_invalid")
        return response_json

    @classmethod
    def _parse_refresh_exchange(cls, *, token_response: dict[str, object]) -> OAuthTokenExchangeDAO:
        """Validate a refresh response into the foundation's token-exchange DAO."""
        expires_in: object = token_response.get("expires_in")
        access_token: object = token_response.get("access_token")
        refresh_token: object = token_response.get("refresh_token")
        if not isinstance(access_token, str):
            raise ConnectorConfigError("mcp_refresh_response_invalid")
        try:
            return OAuthTokenExchangeDAO(
                access_token=access_token,
                refresh_token=refresh_token if isinstance(refresh_token, str) else None,
                token_type=str(token_response.get("token_type") or "Bearer"),
                expires_at=cls._expires_at(expires_in=expires_in),
                granted_scopes=cls._parse_scope_text(scope_value=token_response.get("scope")),
            )
        except (KeyError, ValidationError, TypeError, ValueError):
            raise ConnectorConfigError("mcp_refresh_response_invalid") from None

    @staticmethod
    def _expires_at(*, expires_in: object) -> Optional[datetime]:
        """Convert a numeric ``expires_in`` into an aware UTC expiry, ignoring absent values."""
        if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)):
            return None
        return datetime.now(timezone.utc) + timedelta(seconds=float(expires_in))

    @staticmethod
    def _durable_extra_secrets(*, extra_secrets: Mapping[str, str]) -> dict[str, str]:
        """Carry only the refresh client forward; never superseded token or metadata JSON documents."""
        return McpOAuthRefreshClientDAO.from_extra_secrets(extra_secrets=extra_secrets).to_extra_secrets()

    @staticmethod
    def _parse_scope_text(*, scope_value: object) -> Optional[tuple[str, ...]]:
        """Convert a standards-shaped OAuth scope string into sorted unique grants."""
        if scope_value is None:
            return None
        if not isinstance(scope_value, str):
            raise ConnectorConfigError("mcp_oauth_scope_invalid")
        return tuple(sorted(set(scope_value.split())))


class _McpOAuthAuthorization:
    """Own one provisional MCP OAuth attempt: loopback listener, SDK provider and captured grant.

    The SDK performs discovery, DCR, PKCE and the code exchange, writing only to an in-memory
    buffer. This owner presents the SDK's authorization URL, accepts exactly one strict redirect
    (loopback or manually pasted), captures issuer metadata and builds the uncommitted credential.
    """

    def __init__(
        self,
        *,
        binding_config: McpBindingConfigDAO,
        callbacks: AuthCallbacksProtocol,
        browser_host: BrowserHost,
        secret_redactor: SecretRedactor,
    ) -> None:
        """Retain the attempt's collaborators; nothing binds until ``start()``."""
        self._binding_config: McpBindingConfigDAO = binding_config
        self._callbacks: AuthCallbacksProtocol = callbacks
        self._browser_host: BrowserHost = browser_host
        self._secret_redactor: SecretRedactor = secret_redactor
        self._provisional_buffer: dict[str, str] = {}
        self._runner: Optional[web.AppRunner] = None
        self._redirect_uri: Optional[str] = None
        self._expected_state: Optional[str] = None
        self._redirect_response: Optional[asyncio.Future[str]] = None
        self._oauth_provider: Optional[OAuthClientProvider] = None

    async def start(self) -> OAuthClientProvider:
        """Bind the loopback callback, then build the SDK provider registered for that exact URI.

        Returns:
            OAuthClientProvider: Provisional SDK auth for the discovery transport only.

        Raises:
            ConnectorAuthError: The loopback callback port cannot be bound.
        """
        callback_app: web.Application = web.Application()
        callback_app.router.add_get("/callback", self._capture_redirect)
        self._runner = web.AppRunner(app=callback_app, access_log=None)
        await self._runner.setup()
        site: web.TCPSite = web.TCPSite(
            runner=self._runner, host="127.0.0.1", port=self._binding_config.server.oauth_redirect_port
        )
        try:
            await site.start()
        except OSError:
            raise ConnectorAuthError("mcp_oauth_callback_unavailable") from None
        bound_port: int = self._bound_port(runner=self._runner)
        self._redirect_uri = f"http://127.0.0.1:{bound_port}/callback"
        self._redirect_response = asyncio.get_running_loop().create_future()
        self._oauth_provider = OAuthClientProvider(
            server_url=self._binding_config.server.url or "",
            client_metadata=OAuthClientMetadata(
                redirect_uris=[AnyUrl(self._redirect_uri)],
                token_endpoint_auth_method="none",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                client_name=self._binding_config.server.oauth_client_name,
                scope=self._binding_config.requested_oauth_scope,
            ),
            storage=SqliteMcpTokenStorage(
                provisional_buffer=self._provisional_buffer, redactor=self._secret_redactor
            ),
            redirect_handler=self._present_authorization,
            callback_handler=self._read_authorization_response,
        )
        return self._oauth_provider

    def build_grant(self) -> McpOAuthGrantDAO:
        """Build the uncommitted credential from the SDK's provisional tokens, DCR data and metadata.

        Raises:
            ConnectorAuthError: The SDK finished discovery without a complete OAuth grant.
            ConnectorSecurityError: The issuer's token endpoint is not bound to that issuer.
        """
        try:
            oauth_token: OAuthToken = OAuthToken.model_validate_json(
                self._provisional_buffer[_MCP_OAUTH_TOKENS_KEY]
            )
            client_info: OAuthClientInformationFull = OAuthClientInformationFull.model_validate_json(
                self._provisional_buffer[_MCP_CLIENT_INFO_KEY]
            )
            oauth_metadata: Optional[OAuthMetadata] = self._require_provider().context.oauth_metadata
            if oauth_metadata is None or not client_info.client_id:
                raise ValueError("incomplete provisional OAuth state")
        except (KeyError, ValidationError, TypeError, ValueError):
            raise ConnectorAuthError("mcp_oauth_credentials_missing") from None
        token_endpoint: str = str(oauth_metadata.token_endpoint)
        if not GenericMcpConnectorAdapter._is_issuer_bound_endpoint(
            endpoint_url=token_endpoint,
            issuer_url=str(oauth_metadata.issuer),
            resource_url=self._binding_config.server.url or "",
        ):
            raise ConnectorSecurityError("mcp_oauth_token_endpoint_untrusted")
        refresh_client: McpOAuthRefreshClientDAO = McpOAuthRefreshClientDAO(
            client_id=client_info.client_id,
            client_secret=client_info.client_secret,
            uses_basic_auth=client_info.token_endpoint_auth_method == "client_secret_basic",
            token_endpoint=token_endpoint,
        )
        granted_scopes: tuple[str, ...] = GenericMcpConnectorAdapter._parse_scope_text(
            scope_value=oauth_token.scope
        ) or tuple(sorted(set((self._binding_config.requested_oauth_scope or "").split())))
        return McpOAuthGrantDAO(
            credential=ProviderCredentialDAO(
                access_token=oauth_token.access_token,
                refresh_token=oauth_token.refresh_token,
                token_type="Bearer",
                extra_secrets=refresh_client.to_extra_secrets(),
            ),
            granted_scopes=granted_scopes,
            expires_at=GenericMcpConnectorAdapter._expires_at(expires_in=oauth_token.expires_in),
        )

    async def close(self) -> None:
        """Release the loopback listener; safe to call after a failed or partial start."""
        if self._redirect_response is not None and not self._redirect_response.done():
            self._redirect_response.cancel()
        if self._runner is not None:
            runner: web.AppRunner = self._runner
            self._runner = None
            await runner.cleanup()

    async def _present_authorization(self, authorization_url: str) -> None:
        """SDK redirect handler: bind the attempt's state, then present the URL to the operator.

        Args:
            authorization_url (str): SDK-built authorize URL carrying state, PKCE challenge and redirect.

        Raises:
            ConnectorAuthError: The SDK URL lacks one state or targets a different redirect URI.
        """
        query: dict[str, list[str]] = parse_qs(urlsplit(authorization_url).query, keep_blank_values=True)
        states: list[str] = query.get("state", [])
        if len(states) != 1 or not states[0] or query.get("redirect_uri") != [self._require_redirect_uri()]:
            raise ConnectorAuthError("mcp_oauth_authorization_url_invalid")
        self._expected_state = states[0]
        self._secret_redactor.register_secret(value=states[0])
        await self._callbacks.present_authorization(
            presentation=AuthorizationPresentationDAO(
                authorize_url=authorization_url,
                redirect_uri=self._require_redirect_uri(),
                instructions="Approve the MCP server authorization and return to Slo.",
            ),
            is_graphical_host=self._browser_host.can_open_graphical_browser(),
        )

    async def _read_authorization_response(self) -> tuple[str, Optional[str]]:
        """SDK callback handler: race loopback and pasted redirects, accepting only a strict match.

        Returns:
            tuple[str, Optional[str]]: The validated authorization code and the attempt's state.

        Raises:
            ConnectorAuthError: The redirect is malformed, mismatched or carries a provider error.
        """
        if self._redirect_response is None or self._expected_state is None:
            raise ConnectorAuthError("mcp_oauth_callback_unavailable")
        manual_response: asyncio.Task[str] = asyncio.ensure_future(self._callbacks.wait_for_manual_response())
        try:
            await asyncio.wait(
                {self._redirect_response, manual_response}, return_when=asyncio.FIRST_COMPLETED
            )
            response_url: str = (
                self._redirect_response.result()
                if self._redirect_response.done()
                else manual_response.result()
            )
        finally:
            manual_response.cancel()
            await asyncio.gather(manual_response, return_exceptions=True)
        try:
            authorization_code = AuthorizationResponseParser.parse_strict(
                authorization_response=response_url,
                expected_state=self._expected_state,
                expected_redirect_uri=self._require_redirect_uri(),
            )
        except (OAuthStateError, ValueError):
            raise ConnectorAuthError("mcp_oauth_callback_invalid") from None
        return authorization_code.code, self._expected_state

    async def _capture_redirect(self, request: web.Request) -> web.Response:
        """aiohttp handler: register incoming OAuth values as secrets, then hand over the first redirect."""
        for secret_field in ("code", "state"):
            for secret_value in request.query.getall(secret_field, []):
                self._secret_redactor.register_secret(value=secret_value)
        if self._redirect_response is not None and not self._redirect_response.done():
            self._redirect_response.set_result(str(request.url))
        return web.Response(text="Authorization received. You may return to Slo.")

    def _require_redirect_uri(self) -> str:
        """Return the bound loopback redirect URI."""
        if self._redirect_uri is None:
            raise ConnectorAuthError("mcp_oauth_callback_unavailable")
        return self._redirect_uri

    def _require_provider(self) -> OAuthClientProvider:
        """Return the started SDK provider."""
        if self._oauth_provider is None:
            raise ConnectorAuthError("mcp_oauth_callback_unavailable")
        return self._oauth_provider

    @staticmethod
    def _bound_port(*, runner: web.AppRunner) -> int:
        """Read the actually bound loopback port (the configured port may be ephemeral zero)."""
        for address in runner.addresses:
            if isinstance(address, tuple) and len(address) >= 2 and isinstance(address[1], int):
                return address[1]
        raise ConnectorAuthError("mcp_oauth_callback_unavailable")
