"""MCP server management service (spec 121): ``add``, ``login``, ``logout``, the probe and its callbacks."""

from __future__ import annotations

from typing import Literal, Optional

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.dao import (
    BindingInspectionDAO,
    ConnectionStatusDAO,
    ConnectorAuthMethod,
    ConnectRequestDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorDisabledError,
    ConnectorReauthRequiredError,
    UnknownConnectorError,
)
from src.connectors.mcp.adapter import McpBindingConfigDAO
from src.connectors.mcp.server import (
    McpLoginOutcomeDAO,
    McpLoginRoute,
    McpLogoutOutcomeDAO,
    McpLogoutRoute,
    McpProbeOutcome,
    McpServerNameDAO,
    McpServerViewDAO,
    McpTokenInputDAO,
)
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.registry import GENERIC_MCP_ADAPTER_REF
from src.connectors.service import ConnectorService

_PROTECTED_SERVER_ERROR_CODE: str = "mcp_http_401"
_SUPPORTED_TRANSPORT: str = "http"


class McpProvidedTokenCallbacks(AuthCallbacksProtocol):
    """Return a token that was already parsed; never show a prompt and never touch stdin.

    Any other interactive request raises, as ``McpNoPromptCallbacks`` does.
    """

    def __init__(self, *, token: str) -> None:
        """Hold the token in memory only.

        Args:
            token (str): The static Bearer token taken from ``--header``.
        """
        self._token: str = token

    def __repr__(self) -> str:
        """Keep the token out of repr and tracebacks."""
        return f"{type(self).__name__}()"

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Refuse to present an authorization URL."""
        raise ConnectorAuthError("mcp_interactive_input_not_allowed")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Return the provided token without prompting."""
        return self._token

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Refuse to prompt for text."""
        raise ConnectorAuthError("mcp_interactive_input_not_allowed")

    async def wait_for_manual_response(self) -> str:
        """Refuse to wait for a pasted redirect."""
        raise ConnectorAuthError("mcp_interactive_input_not_allowed")


class McpNoPromptCallbacks(AuthCallbacksProtocol):
    """Refuses every interactive request with ``ConnectorAuthError("mcp_interactive_input_not_allowed")``."""

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Refuse to present an authorization URL."""
        raise ConnectorAuthError("mcp_interactive_input_not_allowed")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Refuse to prompt for a secret."""
        raise ConnectorAuthError("mcp_interactive_input_not_allowed")

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Refuse to prompt for text."""
        raise ConnectorAuthError("mcp_interactive_input_not_allowed")

    async def wait_for_manual_response(self) -> str:
        """Refuse to wait for a pasted redirect."""
        raise ConnectorAuthError("mcp_interactive_input_not_allowed")


class McpServerService:
    """Own MCP server management: names, the probe and the login and logout routes."""

    def __init__(self, *, connector_service: ConnectorService) -> None:
        """Bind the connector service that owns locks, the compare-and-swap and persistence.

        Args:
            connector_service (ConnectorService): The service every read and write goes through.
        """
        self._connector_service: ConnectorService = connector_service

    async def add(
        self,
        *,
        name: str,
        transport: str,
        url: str,
        token_input: Optional[McpTokenInputDAO] = None,
        prompt_callbacks: Optional[AuthCallbacksProtocol] = None,
    ) -> McpServerViewDAO:
        """Probe an MCP server first; save it only if it answered as an MCP server.

        Without ``token_input``: saves ``connected`` (tools listed) or ``needs_login`` (HTTP 401).
        With ``token_input``: skips the unauthenticated probe, runs one authenticated connect
        (auth mode ``api_token``) and saves ``connected`` only when the server accepts the token.
        Anything else saves nothing.

        Args:
            name (str): Server name as typed.
            transport (str): CLI transport word; only ``http`` is supported.
            url (str): Streamable-HTTP MCP URL.
            token_input (Optional[McpTokenInputDAO]): Parsed ``--header`` or ``--token-prompt``.
            prompt_callbacks (Optional[AuthCallbacksProtocol]): The hidden-prompt owner, used only for
                ``--token-prompt`` and only after the URL guard passed.

        Returns:
            McpServerViewDAO: The saved server.

        Raises:
            ConnectorConfigError: Invalid name, unsupported transport, reserved or already-bound id, bad
                discovery data, ``connector_already_registered`` after a lost concurrent add.
            ConnectorSecurityError: Unsafe URL, or ``mcp_api_token_invalid``.
            pydantic.ValidationError: Malformed URL.
            ConnectorTransportError: The server is unreachable or refused the probe.
            ConnectorScopeError: ``mcp_http_insufficient_scope``.
            ConnectorAuthError: ``mcp_api_token_rejected``, ``account_identity_mismatch``.
            ConnectorStaleAuthorizationError: ``concurrent_first_connect_superseded``.
        """
        server_name: McpServerNameDAO = McpServerNameDAO.parse(text=name)
        if transport != _SUPPORTED_TRANSPORT:
            raise ConnectorConfigError("mcp_transport_unsupported")
        binding_config: McpBindingConfigDAO = McpBindingConfigDAO.for_http_server(
            connector_id=server_name.connector_id,
            display_name=server_name.display_name,
            url=url,
            auth_mode="api_token" if token_input is not None else "oauth_mcp",
        )
        await self._connector_service.ensure_connector_id_available(connector_id=server_name.connector_id)
        warnings: tuple[str, ...] = (
            await self._connect_with_token(
                binding_config=binding_config, token_input=token_input, prompt_callbacks=prompt_callbacks
            )
            if token_input is not None
            else await self._save_after_probe(binding_config=binding_config)
        )
        return (await self._read_view(name=server_name)).with_warnings(warnings=warnings)

    async def _connect_with_token(
        self,
        *,
        binding_config: McpBindingConfigDAO,
        token_input: McpTokenInputDAO,
        prompt_callbacks: Optional[AuthCallbacksProtocol],
    ) -> tuple[str, ...]:
        """Run one authenticated connect; it writes once, after the server accepted the token.

        Returns:
            tuple[str, ...]: The connect's operator warnings, such as skipped tools.
        """
        status: ConnectionStatusDAO = await self._connector_service.connect(
            request=ConnectRequestDAO(
                connector_id=binding_config.connector_id,
                adapter_reference=GENERIC_MCP_ADAPTER_REF,
                auth_method=ConnectorAuthMethod.API_TOKEN,
                requested_scopes=(),
                acknowledged_risk=False,
                force_reauth=False,
                config=binding_config.model_dump(mode="json"),
            ),
            callbacks=token_input.auth_callbacks(prompt_callbacks=prompt_callbacks),
        )
        return status.warnings

    async def _save_after_probe(self, *, binding_config: McpBindingConfigDAO) -> tuple[str, ...]:
        """Probe without a credential; register a pending binding only when the server is protected.

        Returns:
            tuple[str, ...]: The probe's operator warnings, such as skipped tools; none when protected.
        """
        outcome, warnings = await self._probe_without_credential(
            binding_config=binding_config.with_auth_mode(auth_mode="none")
        )
        if outcome is McpProbeOutcome.OPEN:
            return warnings
        await self._connector_service.register_pending_binding(
            request=ConnectRequestDAO(
                connector_id=binding_config.connector_id,
                adapter_reference=GENERIC_MCP_ADAPTER_REF,
                auth_method=ConnectorAuthMethod.OAUTH_MCP,
                config=binding_config.model_dump(mode="json"),
            )
        )
        return ()

    async def login(
        self, *, name: str, callbacks: AuthCallbacksProtocol, token_input: Optional[McpTokenInputDAO] = None
    ) -> McpLoginOutcomeDAO:
        """Sign in to a saved server; every config sent is the stored one with only ``auth_mode`` replaced.

        The server's own ``login_route()`` decides: refuse a disabled server, do nothing for a connected
        open server, probe then OAuth, fresh OAuth, or token rotation (the new token is checked by the
        server before anything is written). State is unchanged on every error.

        Args:
            name (str): Server name as typed; any spelling of its connector id finds it.
            callbacks (AuthCallbacksProtocol): Browser and hidden-prompt owner.
            token_input (Optional[McpTokenInputDAO]): Parsed ``--header`` or ``--token-prompt``; only a
                token server accepts it.

        Returns:
            McpLoginOutcomeDAO: The server after login and what login did.

        Raises:
            UnknownConnectorError: ``mcp_server_not_found``.
            ConnectorDisabledError: ``mcp_server_disabled``.
            ConnectorAuthError: Denied, wrong state, timeout, ``mcp_api_token_rejected``.
            ConnectorTransportError: The probe could not reach the server or was refused.
            ConnectorConfigError: ``mcp_server_name_invalid``, ``mcp_header_not_api_token``, bad discovery data.
            ConnectorScopeError: ``mcp_http_insufficient_scope``.
            ConnectorSecurityError: ``mcp_api_token_invalid`` and unsafe stored config.
            ConnectorStaleAuthorizationError: Another process changed the connection.
        """
        server_name: McpServerNameDAO = McpServerNameDAO.parse(text=name)
        view: McpServerViewDAO = await self._read_view(name=server_name)
        if token_input is not None and view.auth_mode != "api_token":
            raise ConnectorConfigError("mcp_header_not_api_token")
        result, warnings = await self._run_login_route(
            view=view, callbacks=callbacks, token_input=token_input
        )
        return McpLoginOutcomeDAO(
            server=(await self._read_view(name=server_name)).with_warnings(warnings=warnings), result=result
        )

    async def logout(self, *, name: str) -> McpLogoutOutcomeDAO:
        """Delete this machine's stored tokens of a saved server; the server and its policies stay.

        Args:
            name (str): Server name as typed.

        Returns:
            McpLogoutOutcomeDAO: The server after logout and what logout did.

        Raises:
            ConnectorConfigError: ``mcp_server_name_invalid``.
            UnknownConnectorError: ``mcp_server_not_found``.
            ConnectorNotConnectedError: ``binding_not_connected`` (disconnected between the read and the reset).
            ConnectorBusyError: ``native_close_timeout`` (in-process callers only).
            ConnectorStaleAuthorizationError: Another process changed the connection.
        """
        server_name: McpServerNameDAO = McpServerNameDAO.parse(text=name)
        view: McpServerViewDAO = await self._read_view(name=server_name)
        if view.logout_route() is McpLogoutRoute.NOTHING_STORED:
            return McpLogoutOutcomeDAO(server=view, result="nothing_stored")
        await self._connector_service.reset_binding_to_pending_login(connector_id=view.connector_id)
        return McpLogoutOutcomeDAO(server=await self._read_view(name=server_name), result="signed_out")

    async def _run_login_route(
        self,
        *,
        view: McpServerViewDAO,
        callbacks: AuthCallbacksProtocol,
        token_input: Optional[McpTokenInputDAO],
    ) -> tuple[Literal["signed_in", "connected_open", "already_ready"], tuple[str, ...]]:
        """Execute the route the view chose and report what happened, with the connect's warnings."""
        route: McpLoginRoute = view.login_route()
        if route is McpLoginRoute.REFUSE_DISABLED:
            raise ConnectorDisabledError("mcp_server_disabled")
        if route is McpLoginRoute.ALREADY_READY:
            return "already_ready", ()
        if route is McpLoginRoute.TOKEN_PROMPT:
            token_warnings: tuple[str, ...] = await self._connect_stored_server(
                binding_config=view.binding_config.with_auth_mode(auth_mode="api_token"),
                auth_method=ConnectorAuthMethod.API_TOKEN,
                callbacks=(
                    token_input.auth_callbacks(prompt_callbacks=callbacks)
                    if token_input is not None
                    else callbacks
                ),
            )
            return "signed_in", token_warnings
        if route is McpLoginRoute.PROBE_THEN_OAUTH:
            outcome, probe_warnings = await self._probe_without_credential(
                binding_config=view.binding_config.with_auth_mode(auth_mode="none")
            )
            if outcome is McpProbeOutcome.OPEN:
                return "connected_open", probe_warnings
        oauth_warnings: tuple[str, ...] = await self._connect_stored_server(
            binding_config=view.binding_config.with_auth_mode(auth_mode="oauth_mcp"),
            auth_method=ConnectorAuthMethod.OAUTH_MCP,
            callbacks=callbacks,
        )
        return "signed_in", oauth_warnings

    async def _connect_stored_server(
        self,
        *,
        binding_config: McpBindingConfigDAO,
        auth_method: ConnectorAuthMethod,
        callbacks: AuthCallbacksProtocol,
    ) -> tuple[str, ...]:
        """Sign in again with a fresh credential; ``connect`` writes once, after the server answered.

        Returns:
            tuple[str, ...]: The connect's operator warnings, such as skipped tools.
        """
        status: ConnectionStatusDAO = await self._connector_service.connect(
            request=ConnectRequestDAO(
                connector_id=binding_config.connector_id,
                adapter_reference=GENERIC_MCP_ADAPTER_REF,
                auth_method=auth_method,
                requested_scopes=(),
                acknowledged_risk=False,
                force_reauth=True,
                config=binding_config.model_dump(mode="json"),
            ),
            callbacks=callbacks,
        )
        return status.warnings

    async def get(self, *, name: str) -> McpServerViewDAO:
        """Read one saved MCP server. Never creates ``connectors.db``.

        Args:
            name (str): Server name as typed; any spelling of its connector id finds it.

        Returns:
            McpServerViewDAO: The secret-free view of the server.

        Raises:
            ConnectorConfigError: ``mcp_server_name_invalid``.
            UnknownConnectorError: ``mcp_server_not_found`` for an unknown, built-in or stdio id.
            ConnectorConfigError: ``invalid_mcp_connector_id`` when the stored config no longer validates.
            ConnectorSecurityError: ``secret_in_mcp_server_config`` when the stored config no longer validates.
            pydantic.ValidationError: The stored config no longer parses.
        """
        return await self._read_view(name=McpServerNameDAO.parse(text=name))

    async def list_servers(self) -> list[McpServerViewDAO]:
        """List every saved HTTP MCP server sorted by connector id. Offline; never creates ``connectors.db``.

        Built-in connectors and stdio MCP bindings are left out. One stored config that no longer validates
        fails the whole call, so a server that exists is never hidden.

        Returns:
            list[McpServerViewDAO]: Secret-free views; empty when nothing is saved.

        Raises:
            ConnectorConfigError: ``invalid_mcp_connector_id`` for a stored config that no longer validates.
            ConnectorSecurityError: ``secret_in_mcp_server_config`` for such a config.
            pydantic.ValidationError: A stored config no longer parses.
        """
        inspections: list[BindingInspectionDAO] = await self._connector_service.inspect_bindings(
            adapter_ref=GENERIC_MCP_ADAPTER_REF
        )
        return [
            McpServerViewDAO.from_inspection(
                inspection=inspection, database_path=self._connector_service.connectors_db_path
            )
            for inspection in self._http_inspections(inspections=inspections)
        ]

    async def _read_view(self, *, name: McpServerNameDAO) -> McpServerViewDAO:
        """Read the saved server by connector id and build its view.

        The typed name only finds the server; it never changes the stored display name.

        Raises:
            UnknownConnectorError: ``mcp_server_not_found`` when nothing matches.
        """
        inspections: list[BindingInspectionDAO] = await self._connector_service.inspect_bindings(
            adapter_ref=GENERIC_MCP_ADAPTER_REF, connector_id=name.connector_id
        )
        http_inspections: list[BindingInspectionDAO] = self._http_inspections(inspections=inspections)
        if not http_inspections:
            raise UnknownConnectorError("mcp_server_not_found")
        return McpServerViewDAO.from_inspection(
            inspection=http_inspections[0], database_path=self._connector_service.connectors_db_path
        )

    @staticmethod
    def _http_inspections(*, inspections: list[BindingInspectionDAO]) -> list[BindingInspectionDAO]:
        """Keep only the streamable-HTTP MCP bindings; stdio is not managed by ``slo mcp``."""
        return [
            inspection for inspection in inspections if inspection.binding.transport_mode.value == "mcp_http"
        ]

    async def _probe_without_credential(
        self, *, binding_config: McpBindingConfigDAO
    ) -> tuple[McpProbeOutcome, tuple[str, ...]]:
        """Run ``ConnectorService.connect`` once with no credential and no prompt.

        Args:
            binding_config (McpBindingConfigDAO): The server's config with ``auth_mode="none"``: ``add``
                passes the config it just built, ``login`` the stored one; both via ``with_auth_mode``.

        Returns:
            tuple[McpProbeOutcome, tuple[str, ...]]: ``OPEN`` when connect committed a connected binding (auth
                method ``none``, empty credential), ``PROTECTED`` when the server answered ``401`` (nothing was
                written); with the connect's operator warnings (none when protected).

        Raises:
            ConnectorError: Any other probe failure, unchanged; nothing was written.
        """
        try:
            status: ConnectionStatusDAO = await self._connector_service.connect(
                request=ConnectRequestDAO(
                    connector_id=binding_config.connector_id,
                    adapter_reference=GENERIC_MCP_ADAPTER_REF,
                    auth_method=ConnectorAuthMethod.NONE,
                    requested_scopes=(),
                    acknowledged_risk=False,
                    force_reauth=False,
                    config=binding_config.model_dump(mode="json"),
                ),
                callbacks=McpNoPromptCallbacks(),
            )
        except ConnectorReauthRequiredError as error:
            if error.error_code != _PROTECTED_SERVER_ERROR_CODE:
                raise
            return McpProbeOutcome.PROTECTED, ()
        return McpProbeOutcome.OPEN, status.warnings
