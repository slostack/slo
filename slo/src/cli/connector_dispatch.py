"""Runtime and output ownership for connector CLI operations."""

from __future__ import annotations

import asyncio
import getpass
import sys
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal, Optional

import typer
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.dao import (
    ActionPolicyDAO,
    ActionPolicyMode,
    ConnectRequestDAO,
    ConnectorDescriptorDAO,
    ConnectionStatusDAO,
    ConnectorAuthMethod,
    DisconnectResultDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorBlockedDecisionError,
    ConnectorBusyError,
    ConnectorConfigError,
    ConnectorDisabledError,
    ConnectorError,
    ConnectorModeMismatchError,
    ConnectorNotConnectedError,
    ConnectorReauthRequiredError,
    ConnectorScopeError,
    ConnectorSecurityError,
    ConnectorSharedAccountError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
    UnknownConnectorError,
)
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.registry import GENERIC_MCP_ADAPTER_REF, ConnectorRegistry
from src.connectors.service import ConnectorService

__all__ = [
    "ConnectorAuthCallbacksFactory",
    "ConnectorDispatch",
    "ConnectorServiceFactory",
    "McpConnectOptionsDAO",
    "TerminalAuthCallbacks",
]

EXIT_OK: int = 0
EXIT_FAILED: int = 1
EXIT_CONFIG: int = 2
EXIT_AUTH: int = 3
EXIT_BLOCKED: int = 4

_EXIT_CODES_BY_ERROR: dict[type[BaseException], int] = {
    ConnectorConfigError: EXIT_CONFIG,
    UnknownConnectorError: EXIT_CONFIG,
    ConnectorSecurityError: EXIT_CONFIG,
    ConnectorAuthError: EXIT_AUTH,
    ConnectorReauthRequiredError: EXIT_AUTH,
    ConnectorScopeError: EXIT_AUTH,
    ConnectorNotConnectedError: EXIT_AUTH,
    ConnectorStaleAuthorizationError: EXIT_AUTH,
    ConnectorDisabledError: EXIT_BLOCKED,
    ConnectorBlockedDecisionError: EXIT_BLOCKED,
    ConnectorSharedAccountError: EXIT_BLOCKED,
    ConnectorBusyError: EXIT_BLOCKED,
    ConnectorModeMismatchError: EXIT_BLOCKED,
    ConnectorTransportError: EXIT_FAILED,
}


if TYPE_CHECKING:
    from src.connectors.mcp.adapter import McpAuthMode

_AUTH_METHOD_BY_MCP_MODE: dict[str, ConnectorAuthMethod] = {
    "none": ConnectorAuthMethod.NONE,
    "api_token": ConnectorAuthMethod.API_TOKEN,
    "oauth_mcp": ConnectorAuthMethod.OAUTH_MCP,
}


class McpConnectOptionsDAO(BaseModel):
    """Raw generic MCP connect flags, validated only when converted into persisted binding config."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    stdio_command: Optional[str] = Field(default=None, description="Trusted local stdio server executable.")
    stdio_args: tuple[str, ...] = Field(default=(), description="Secret-free stdio arguments in order.")
    stdio_cwd: Optional[str] = Field(default=None, description="Optional stdio working directory.")
    http_url: Optional[str] = Field(default=None, description="HTTPS MCP resource URL.")
    auth_mode: str = Field(default="none", description="Requested MCP authentication mode as typed.")
    read_only_upstream_tools: tuple[str, ...] = Field(
        default=(), description="Upstream tool names the operator declares read-only."
    )
    name_map_entries: tuple[str, ...] = Field(default=(), description="Raw upstream=action_id mapping flags.")
    scope_entries: tuple[str, ...] = Field(default=(), description="Raw action_id=scope[,scope] flags.")

    @property
    def is_requested(self) -> bool:
        """Report whether any generic MCP connect flag was supplied."""
        return bool(
            self.stdio_command
            or self.stdio_args
            or self.stdio_cwd
            or self.http_url
            or self.auth_mode != "none"
            or self.read_only_upstream_tools
            or self.name_map_entries
            or self.scope_entries
        )

    def to_binding_config(self, *, connector_id: str) -> dict[str, object]:
        """Build the exact secret-free persisted MCP binding config for one connector.

        Args:
            connector_id (str): Connector identity the binding is persisted under.

        Returns:
            dict[str, object]: JSON-ready ``McpBindingConfigDAO`` fields.

        Raises:
            ConnectorConfigError: Transport selection or mapping flags are malformed.
            ConnectorSecurityError: The server settings embed credential-bearing values.
            ValidationError: Field values violate the persisted MCP binding contract.
        """
        from src.connectors.mcp.adapter import McpBindingConfigDAO
        from src.connectors.mcp.client import McpServerConfigDAO

        if self._transport_mode() == "mcp_http":
            return McpBindingConfigDAO.for_http_server(
                connector_id=connector_id,
                display_name=connector_id,
                url=str(self.http_url),
                auth_mode=self.mcp_auth_mode(),
                read_only_upstream_tools=self.read_only_upstream_tools,
                canonical_name_map=self._canonical_name_map(),
                accepted_scope_sets_by_action=self._accepted_scope_sets_by_action(),
            ).model_dump(mode="json")
        server_config: McpServerConfigDAO = McpServerConfigDAO(
            transport_mode=self._transport_mode(),
            command=self.stdio_command,
            args=self.stdio_args,
            cwd=self.stdio_cwd,
            url=self.http_url,
        )
        return McpBindingConfigDAO.model_validate(
            {
                "connector_id": connector_id,
                "display_name": connector_id,
                "server": server_config,
                "auth_mode": self.auth_mode,
                "read_only_upstream_tools": self.read_only_upstream_tools,
                "canonical_name_map": self._canonical_name_map(),
                "accepted_scope_sets_by_action": self._accepted_scope_sets_by_action(),
            }
        ).model_dump(mode="json")

    def connector_auth_method(self) -> ConnectorAuthMethod:
        """Map the MCP auth mode to the connection auth method: none, api_token or oauth_mcp."""
        return _AUTH_METHOD_BY_MCP_MODE[self.mcp_auth_mode()]

    def mcp_auth_mode(self) -> McpAuthMode:
        """Validate the raw ``--mcp-auth`` string against the MCP auth modes.

        Returns:
            McpAuthMode: The validated mode.

        Raises:
            ValidationError: The string is not a known mode.
        """
        from src.connectors.mcp.adapter import McpAuthMode as _McpAuthMode

        return TypeAdapter(_McpAuthMode).validate_python(self.auth_mode)

    def _transport_mode(self) -> Literal["mcp_stdio", "mcp_http"]:
        """Require exactly one transport flag."""
        if bool(self.stdio_command) == bool(self.http_url):
            raise ConnectorConfigError("mcp_transport_required")
        return "mcp_stdio" if self.stdio_command else "mcp_http"

    def _canonical_name_map(self) -> dict[str, str]:
        """Parse ``upstream=action_id`` flags without echoing malformed values."""
        canonical_name_map: dict[str, str] = {}
        for name_map_entry in self.name_map_entries:
            upstream_tool_name, separator, action_id = name_map_entry.partition("=")
            if not separator or not upstream_tool_name or not action_id:
                raise ConnectorConfigError("mcp_name_map_invalid")
            canonical_name_map[upstream_tool_name] = action_id
        return canonical_name_map

    def _accepted_scope_sets_by_action(self) -> dict[str, tuple[tuple[str, ...], ...]]:
        """Parse ``action_id=scope[,scope]`` flags; repeated actions add alternative scope sets."""
        accepted_scope_sets: dict[str, tuple[tuple[str, ...], ...]] = {}
        for scope_entry in self.scope_entries:
            action_id, separator, scope_text = scope_entry.partition("=")
            scope_set: tuple[str, ...] = tuple(
                sorted({scope.strip() for scope in scope_text.split(",") if scope.strip()})
            )
            if not separator or not action_id or not scope_set:
                raise ConnectorConfigError("mcp_scope_invalid")
            accepted_scope_sets[action_id] = (*accepted_scope_sets.get(action_id, ()), scope_set)
        return accepted_scope_sets


class TerminalAuthCallbacks(AuthCallbacksProtocol):
    """Provide secret-safe terminal prompts and interruptible redirect input."""

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Print the machine-readable authorize URL and user instructions."""
        del is_graphical_host
        typer.echo(message=f"authorize_url: {presentation.authorize_url}")
        typer.echo(message=presentation.instructions, err=True)

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Read a secret only from a TTY without echoing its value."""
        del field_name
        if not sys.stdin.isatty():
            raise ConnectorConfigError("interactive_input_requires_tty")
        return await asyncio.to_thread(getpass.getpass, prompt_label)

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Read ordinary text only from a TTY and apply its declared default."""
        del field_name
        if not sys.stdin.isatty():
            raise ConnectorConfigError("interactive_input_requires_tty")
        prompt: str = f"{prompt_label} [{default}]: " if default is not None else f"{prompt_label}: "
        entered_text: str = await asyncio.to_thread(input, prompt)
        return entered_text or default or ""

    async def wait_for_manual_response(self) -> str:
        """Wait for a pasted redirect using an event-loop reader that cancellation removes."""
        if not sys.stdin.isatty():
            await asyncio.Future()
            raise AssertionError("Non-TTY redirect input cannot complete")
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        response_future: asyncio.Future[str] = loop.create_future()
        stdin_fd: int = sys.stdin.fileno()

        def complete_from_stdin() -> None:
            """Read one redirect after the event loop reports stdin readiness."""
            response_text: str = sys.stdin.readline().strip()
            if not response_future.done():
                response_future.set_result(response_text)

        loop.add_reader(stdin_fd, complete_from_stdin)
        try:
            typer.echo(message="Paste the full authorization redirect URL:", err=True)
            return await response_future
        finally:
            loop.remove_reader(stdin_fd)


ConnectorOperation = Callable[[ConnectorService], Awaitable[int]]
ConnectorServiceFactory = Callable[[], ConnectorService]
ConnectorAuthCallbacksFactory = Callable[[], AuthCallbacksProtocol]


class ConnectorDispatch:
    """Run one service-owned connector operation and map its safe outcome to an exit code."""

    @classmethod
    def connect(
        cls,
        *,
        connector_id: str,
        adapter_reference: Optional[str],
        auth_method: Optional[str],
        scopes: Optional[str],
        acknowledged_risk: bool,
        force_reauth: bool,
        mcp_options: Optional[McpConnectOptionsDAO] = None,
        service_factory: Optional[ConnectorServiceFactory] = None,
        auth_callbacks_factory: Optional[ConnectorAuthCallbacksFactory] = None,
    ) -> int:
        """Validate CLI values, authenticate the connector and print its safe status.

        Args:
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder used by embedding callers.
                Defaults to ``ConnectorService.build``.
            auth_callbacks_factory (Optional[ConnectorAuthCallbacksFactory]): Interactive input provider used
                instead of the terminal callbacks. Defaults to ``TerminalAuthCallbacks``.

        Returns:
            int: Safe CLI exit code for the connection outcome.
        """
        try:
            request: ConnectRequestDAO = (
                cls._build_mcp_connect_request(
                    connector_id=connector_id,
                    adapter_reference=adapter_reference,
                    auth_method=auth_method,
                    scopes=scopes,
                    acknowledged_risk=acknowledged_risk,
                    force_reauth=force_reauth,
                    mcp_options=mcp_options,
                )
                if mcp_options is not None and mcp_options.is_requested
                else ConnectRequestDAO(
                    connector_id=connector_id,
                    adapter_reference=adapter_reference,
                    auth_method=ConnectorAuthMethod(auth_method) if auth_method is not None else None,
                    requested_scopes=cls._parse_scopes(scopes=scopes),
                    acknowledged_risk=acknowledged_risk,
                    force_reauth=force_reauth,
                )
            )
        except (ValidationError, ValueError, ConnectorError) as error:
            return cls.report_error(error=error)

        async def operation(service: ConnectorService) -> int:
            """Check built-in eligibility, connect and print its safe status."""
            descriptor: Optional[ConnectorDescriptorDAO] = cls._builtin_descriptor(connector_id=connector_id)
            if descriptor is not None:
                service.inspect_eligibility(
                    connector_id=connector_id,
                    acknowledged_risk=acknowledged_risk,
                    descriptor=descriptor,
                ).ensure_eligible()
            auth_callbacks: AuthCallbacksProtocol = (
                auth_callbacks_factory() if auth_callbacks_factory is not None else TerminalAuthCallbacks()
            )
            status: ConnectionStatusDAO = await service.connect(request=request, callbacks=auth_callbacks)
            cls._print_statuses(statuses=[status])
            cls.report_warnings(warnings=status.warnings)
            return EXIT_OK

        return cls.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def _build_mcp_connect_request(
        cls,
        *,
        connector_id: str,
        adapter_reference: Optional[str],
        auth_method: Optional[str],
        scopes: Optional[str],
        acknowledged_risk: bool,
        force_reauth: bool,
        mcp_options: McpConnectOptionsDAO,
    ) -> ConnectRequestDAO:
        """Translate generic MCP flags into a connect request for the generic MCP adapter.

        Raises:
            ConnectorConfigError: MCP flags conflict with ``--adapter``/``--auth-method`` or are malformed.
            ConnectorSecurityError: MCP server settings embed credential-bearing values.
            ValidationError: MCP binding fields violate the persisted contract.
        """
        if adapter_reference is not None or auth_method is not None:
            raise ConnectorConfigError("mcp_options_conflict")
        return ConnectRequestDAO(
            connector_id=connector_id,
            adapter_reference=GENERIC_MCP_ADAPTER_REF,
            auth_method=mcp_options.connector_auth_method(),
            requested_scopes=cls._parse_scopes(scopes=scopes),
            acknowledged_risk=acknowledged_risk,
            force_reauth=force_reauth,
            config=mcp_options.to_binding_config(connector_id=connector_id),
        )

    @classmethod
    def status(
        cls, *, connector_id: Optional[str], service_factory: Optional[ConnectorServiceFactory] = None
    ) -> int:
        """Print current connector status without creating a missing database.

        Args:
            connector_id (Optional[str]): One connector identifier, or all stored connectors.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code.
        """

        async def operation(service: ConnectorService) -> int:
            """Read and print persisted connector status rows."""
            statuses: list[ConnectionStatusDAO] = await service.status(connector_id=connector_id)
            cls._print_statuses(statuses=statuses)
            return EXIT_OK

        return cls.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def refresh(cls, *, connector_id: str, service_factory: Optional[ConnectorServiceFactory] = None) -> int:
        """Force provider-token refresh and print the resulting safe status.

        Args:
            connector_id (str): Connector whose stored credential is refreshed or validated.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code.
        """

        async def operation(service: ConnectorService) -> int:
            """Refresh credentials and print the resulting safe status."""
            status: ConnectionStatusDAO = await service.refresh(connector_id=connector_id)
            cls._print_statuses(statuses=[status])
            return EXIT_OK

        return cls.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def disconnect(
        cls, *, connector_id: str, service_factory: Optional[ConnectorServiceFactory] = None
    ) -> int:
        """Remove one connector binding without remotely revoking shared credentials.

        Args:
            connector_id (str): Connector binding to disconnect.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code, including incomplete local cleanup.
        """

        async def operation(service: ConnectorService) -> int:
            """Disconnect the requested binding and report cleanup state."""
            outcome = await service.disconnect(connector_id=connector_id)
            return cls._report_disconnect(outcome=outcome)

        return cls.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def revoke(
        cls,
        *,
        connector_id: str,
        revoke_shared: bool,
        service_factory: Optional[ConnectorServiceFactory] = None,
    ) -> int:
        """Attempt provider revocation and report any incomplete local cleanup.

        Args:
            connector_id (str): Connector binding whose provider credentials may be revoked.
            revoke_shared (bool): Whether a shared provider connection may be revoked.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code, including unsupported remote revocation warnings.
        """

        async def operation(service: ConnectorService) -> int:
            """Revoke the provider connection and report cleanup state."""
            outcome = await service.disconnect(
                connector_id=connector_id,
                revoke_remote=True,
                revoke_shared_account=revoke_shared,
            )
            return cls._report_disconnect(outcome=outcome)

        return cls.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def policy_set(
        cls,
        *,
        connector_id: str,
        action_id: str,
        mode: ActionPolicyMode,
        service_factory: Optional[ConnectorServiceFactory] = None,
    ) -> int:
        """Persist one action policy and render its safe canonical fields.

        Args:
            connector_id (str): Connector owning the policy.
            action_id (str): Canonical action identifier or supported wildcard.
            mode (ActionPolicyMode): Local permission disposition.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code.
        """

        async def operation(service: ConnectorService) -> int:
            """Refuse blocked built-ins before persistence, then persist and print the policy."""
            descriptor: Optional[ConnectorDescriptorDAO] = cls._builtin_descriptor(connector_id=connector_id)
            if descriptor is not None:
                service.inspect_eligibility(
                    connector_id=connector_id, descriptor=descriptor, context="runtime"
                ).ensure_eligible()
            policy: ActionPolicyDAO = await service.set_policy(
                connector_id=connector_id, action_id=action_id, mode=mode
            )
            typer.echo(
                message=(
                    f"{policy.connector_id}\t{policy.action_id}\t{policy.mode.value}\t"
                    f"{policy.updated_at.isoformat()}"
                )
            )
            return EXIT_OK

        return cls.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def policy_list(
        cls,
        *,
        connector_id: Optional[str] = None,
        service_factory: Optional[ConnectorServiceFactory] = None,
    ) -> int:
        """List connector action policies in deterministic column and row order.

        Args:
            connector_id (Optional[str]): Connector filter, or ``None`` for all policies.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code.
        """

        async def operation(service: ConnectorService) -> int:
            """Read policy rows and render a stable table or the empty-state message."""
            policies: list[ActionPolicyDAO] = await service.list_policies(connector_id=connector_id)
            if not policies:
                typer.echo(message="No connector action policies configured.")
                return EXIT_OK
            typer.echo(message="connector_id\taction_id\tmode\tupdated_at")
            for policy in sorted(policies, key=lambda item: (item.connector_id, item.action_id)):
                typer.echo(
                    message=(
                        f"{policy.connector_id}\t{policy.action_id}\t{policy.mode.value}\t"
                        f"{policy.updated_at.isoformat()}"
                    )
                )
            return EXIT_OK

        return cls.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def with_connector_service(
        cls,
        *,
        operation: ConnectorOperation,
        service_factory: Optional[ConnectorServiceFactory] = None,
        close_service: Optional[Callable[[ConnectorService], Awaitable[None]]] = None,
    ) -> int:
        """Build and close the service while retaining the operation's primary error.

        Args:
            operation (ConnectorOperation): Async operation receiving the built service.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard builder.
            close_service (Optional[Callable[[ConnectorService], Awaitable[None]]]): Optional cleanup seam. Defaults to service.close().

        Returns:
            int: Operation exit code, or a mapped safe error code.
        """

        async def invoke() -> int:
            """Run the command and close its owned service without masking failure."""
            resolved_service_factory: ConnectorServiceFactory = service_factory or ConnectorService.build
            service: ConnectorService = resolved_service_factory()
            primary_error: Optional[BaseException] = None
            exit_code: int = EXIT_OK
            try:
                exit_code = await operation(service)
            except BaseException as error:
                primary_error = error
            try:
                if close_service is None:
                    await service.close()
                else:
                    await close_service(service)
            except BaseException as close_error:
                typer.echo(message=f"connector service close failed: {type(close_error).__name__}", err=True)
                if primary_error is None:
                    primary_error = close_error
            if primary_error is not None:
                return cls.report_error(error=primary_error)
            return exit_code

        try:
            return asyncio.run(invoke())
        except KeyboardInterrupt:
            return EXIT_FAILED

    @staticmethod
    def _builtin_descriptor(*, connector_id: str) -> Optional[ConnectorDescriptorDAO]:
        """Return a pure built-in descriptor without constructing a custom adapter."""
        try:
            return ConnectorRegistry().get_builtin_descriptor(connector_id=connector_id)
        except UnknownConnectorError:
            return None

    @classmethod
    def report_error(cls, *, error: BaseException) -> int:
        """Write only a safe error code or exception type to stderr."""
        if isinstance(error, ValidationError):
            cls._render_validation_error(error=error)
        elif isinstance(error, ConnectorDisabledError) and error.error_code == "retired_connector":
            typer.echo(
                message="Telegram TDLib is retired. New Telegram connections use Telegram Bot.", err=True
            )
        elif isinstance(error, ConnectorError):
            typer.echo(message=f"connector error: {error.error_code or type(error).__name__}", err=True)
        else:
            typer.echo(message=f"connector error: {type(error).__name__}", err=True)
        return cls._exit_code_for_error(error=error)

    @staticmethod
    def report_warnings(*, warnings: tuple[str, ...]) -> None:
        """Print each safe, already-redacted operator warning on stderr as ``connector warning: <text>``.

        Args:
            warnings (tuple[str, ...]): Warnings of a successful operation, such as skipped MCP tools.
        """
        for warning in warnings:
            typer.echo(message=f"connector warning: {warning}", err=True)

    @classmethod
    def _exit_code_for_error(cls, *, error: BaseException) -> int:
        """Select the most-specific configured connector exception code."""
        for error_type in type(error).__mro__:
            exit_code: Optional[int] = _EXIT_CODES_BY_ERROR.get(error_type)
            if exit_code is not None:
                return exit_code
        if isinstance(error, ValidationError) or isinstance(error, ValueError):
            return EXIT_CONFIG
        return EXIT_FAILED

    @staticmethod
    def _render_validation_error(*, error: ValidationError) -> None:
        """Render validation field locations and types without input values."""
        for validation_error in error.errors(include_input=False):
            location: str = ".".join(str(part) for part in validation_error["loc"])
            typer.echo(message=f"connector input error: {location} ({validation_error['type']})", err=True)

    @staticmethod
    def _parse_scopes(*, scopes: Optional[str]) -> tuple[str, ...]:
        """Normalize comma-separated scope input to a sorted unique tuple."""
        if scopes is None:
            return ()
        return tuple(sorted({scope.strip() for scope in scopes.split(",") if scope.strip()}))

    @classmethod
    def _print_statuses(cls, *, statuses: list[ConnectionStatusDAO]) -> None:
        """Write safe connector state fields to stdout without credentials."""
        if not statuses:
            typer.echo(message="No connector bindings.")
            return
        for status in statuses:
            typer.echo(
                message=(
                    f"{status.connector_id}\t{status.status}\t"
                    f"{status.account_label or '-'}\t{','.join(status.granted_scopes)}\t"
                    f"{status.blocked_reason or '-'}"
                )
            )

    @classmethod
    def _report_disconnect(cls, *, outcome: DisconnectResultDAO) -> int:
        """Print lifecycle cleanup outcomes and return failure for incomplete cleanup."""
        local_cleanup_completed: bool = outcome.local_cleanup_completed
        warnings: tuple[str, ...] = outcome.warnings
        for warning in warnings:
            typer.echo(message=f"connector cleanup warning: {warning}", err=True)
            if warning == "telegram_bot_remote_revoke_unsupported":
                typer.echo(message="Telegram Bot token was not revoked; rotate it with BotFather.", err=True)
        if not local_cleanup_completed:
            typer.echo(message="connector cleanup incomplete", err=True)
            return EXIT_FAILED
        typer.echo(message="connector operation complete")
        return EXIT_OK
