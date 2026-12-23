"""Operator-facing values for MCP server management (spec 121).

Imports flow one way: this module may import ``adapter.py`` and core; ``adapter.py`` never imports it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from src.connectors.dao import BindingInspectionDAO, _ensure_identifier
from src.connectors.errors import ConnectorConfigError
from src.connectors.mcp.adapter import McpAuthMode, McpBindingConfigDAO
from src.connectors.protocol import AuthCallbacksProtocol

_SERVER_NAME_RE: re.Pattern[str] = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,47}")
_AUTHORIZATION_HEADER_NAME: str = "authorization"
_BEARER_SCHEME: str = "bearer"

McpTransportName = Literal["http"]

EMPTY_SERVER_LIST_TEXT: str = "No MCP servers configured."
_LIST_COLUMNS: tuple[str, ...] = ("name", "transport", "url", "auth", "status", "tools", "credentials")


class McpServerStatus(str, Enum):
    """Operator-facing status of one saved MCP server."""

    CONNECTED = "connected"
    NEEDS_LOGIN = "needs_login"
    REAUTH_REQUIRED = "reauth_required"
    DISABLED = "disabled"  # display-only: connector_bindings.enabled == 0


_STATUSES_THAT_NEED_LOGIN: frozenset[McpServerStatus] = frozenset(
    {McpServerStatus.NEEDS_LOGIN, McpServerStatus.REAUTH_REQUIRED}
)


class McpCredentialState(str, Enum):
    """Whether a server needs a credential and whether one is stored."""

    NOT_REQUIRED = "not_required"
    NOT_STORED = "not_stored"
    STORED = "stored"


class McpProbeOutcome(str, Enum):
    """What an unauthenticated probe learned about a server that answered as an MCP server.

    There is no "failed" outcome: a failure is an exception, so no caller can ignore it.
    """

    OPEN = "open"
    PROTECTED = "protected"


class McpLoginRoute(str, Enum):
    """What `slo mcp login` must do for one server (spec 121 table 8.6)."""

    REFUSE_DISABLED = "refuse_disabled"
    ALREADY_READY = "already_ready"
    PROBE_THEN_OAUTH = "probe_then_oauth"
    OAUTH = "oauth"
    TOKEN_PROMPT = "token_prompt"


class McpLogoutRoute(str, Enum):
    """What `slo mcp logout` must do for one server (spec 121 table 8.6)."""

    NOTHING_STORED = "nothing_stored"
    RESET = "reset"


class McpServerNameDAO(BaseModel):
    """Operator name and the connector id derived from it."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    display_name: str = Field(description="Name exactly as typed, e.g. 'My-Server'.")
    connector_id: str = Field(description="Canonical id: lower-case, '-' replaced by '_'.")

    @classmethod
    def parse(cls, *, text: str) -> "McpServerNameDAO":
        """Accept ``[A-Za-z][A-Za-z0-9_-]{1,47}``, derive the connector id and check it.

        Args:
            text (str): The name as typed by the operator.

        Returns:
            McpServerNameDAO: The typed spelling and its canonical connector id.

        Raises:
            ConnectorConfigError: ``mcp_server_name_invalid``.
        """
        if not _SERVER_NAME_RE.fullmatch(text):
            raise ConnectorConfigError("mcp_server_name_invalid")
        connector_id: str = text.lower().replace("-", "_")
        try:
            _ensure_identifier(value=connector_id, field_name="connector_id")
        except ValueError:
            raise ConnectorConfigError("mcp_server_name_invalid") from None
        return cls(display_name=text, connector_id=connector_id)


class McpCredentialLocationDAO(BaseModel):
    """Where the credential of one server is looked up."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    state: McpCredentialState = Field(description="Whether a credential is needed and stored.")
    store: Literal["connectors_db"] = Field(description="The credential store.")
    database_path: str = Field(description="Absolute path of connectors.db.")
    connection_id: str = Field(description="provider_credentials key to look up.")
    lookup_order: tuple[Literal["connectors_db"], ...] = Field(description="Sources tried in order.")


class McpServerViewDAO(BaseModel):
    """Operator-facing, secret-free view of one saved MCP server.

    It renders its own summary lines; ``McpDispatch`` owns the first line, messages and stderr.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    binding_config: McpBindingConfigDAO = Field(
        description="Stored, secret-free binding config parsed from config_json; the only config login and the probe start from."
    )
    transport: McpTransportName = Field(description="CLI transport word; http maps to mcp_http.")
    status: McpServerStatus = Field(
        description="Stored connection status, or disabled when the binding is disabled."
    )
    tool_count: int = Field(ge=0, description="Number of cached tool actions.")
    last_error_code: Optional[str] = Field(description="Safe code of the latest error, if any.")
    expires_at: Optional[datetime] = Field(description="Aware UTC access-token expiry, if any.")
    credential_location: McpCredentialLocationDAO = Field(description="Where credentials are looked up.")
    warnings: tuple[str, ...] = Field(
        default=(),
        description="Safe, redacted warnings of the operation that produced this view, such as skipped tools.",
    )

    @property
    def name(self) -> str:
        """Display name as first typed."""
        return self.binding_config.display_name

    @property
    def connector_id(self) -> str:
        """Canonical connector id."""
        return self.binding_config.connector_id

    @property
    def url(self) -> str:
        """Validated, secret-free MCP resource URL."""
        return str(self.binding_config.server.url)

    @property
    def auth_mode(self) -> McpAuthMode:
        """Stored auth mode (the expected mode while not signed in)."""
        return self.binding_config.auth_mode

    def with_warnings(self, *, warnings: tuple[str, ...]) -> "McpServerViewDAO":
        """Return this view carrying the warnings of the operation that produced it.

        Args:
            warnings (tuple[str, ...]): Safe, redacted operator warnings.

        Returns:
            McpServerViewDAO: A copy with ``warnings`` set.
        """
        return self.model_copy(update={"warnings": warnings})

    @classmethod
    def from_inspection(cls, *, inspection: BindingInspectionDAO, database_path: Path) -> "McpServerViewDAO":
        """Parse the stored binding config once, then apply the status and credential-state tables.

        Args:
            inspection (BindingInspectionDAO): One read-only binding and connection pair.
            database_path (Path): Path of ``connectors.db`` for the credential location.

        Returns:
            McpServerViewDAO: The secret-free view.

        Raises:
            pydantic.ValidationError: The stored config no longer parses.
            ConnectorConfigError: ``invalid_mcp_connector_id``.
            ConnectorSecurityError: ``secret_in_mcp_server_config``.
        """
        binding_config: McpBindingConfigDAO = McpBindingConfigDAO.model_validate(inspection.binding.config)
        status: McpServerStatus = (
            McpServerStatus(inspection.connection.status.value)
            if inspection.binding.enabled
            else McpServerStatus.DISABLED
        )
        credential_state: McpCredentialState = (
            McpCredentialState.NOT_REQUIRED
            if binding_config.auth_mode == "none"
            else McpCredentialState.NOT_STORED if inspection.credential_empty else McpCredentialState.STORED
        )
        return cls(
            binding_config=binding_config,
            transport="http",
            status=status,
            tool_count=len(inspection.binding.cached_actions),
            last_error_code=inspection.connection.last_error_code,
            expires_at=inspection.connection.expires_at,
            credential_location=McpCredentialLocationDAO(
                state=credential_state,
                store="connectors_db",
                database_path=str(database_path.resolve()),
                connection_id=inspection.connection.connection_id,
                lookup_order=("connectors_db",),
            ),
        )

    def login_route(self) -> McpLoginRoute:
        """Decide what login does; the first matching row of table 8.6 wins.

        Returns:
            McpLoginRoute: ``refuse_disabled``, ``already_ready``, ``probe_then_oauth``, ``oauth`` or
                ``token_prompt`` (any status of a token server: login always asks for a token again).
        """
        is_connected: bool = self.status is McpServerStatus.CONNECTED
        if self.status is McpServerStatus.DISABLED:
            return McpLoginRoute.REFUSE_DISABLED
        if self.auth_mode == "none" and is_connected:
            return McpLoginRoute.ALREADY_READY
        if not is_connected and self.auth_mode in ("none", "oauth_mcp"):
            return McpLoginRoute.PROBE_THEN_OAUTH
        if is_connected and self.auth_mode == "oauth_mcp":
            return McpLoginRoute.OAUTH
        return McpLoginRoute.TOKEN_PROMPT

    def logout_route(self) -> McpLogoutRoute:
        """Decide what logout does: nothing for an open server or an empty credential, else a reset."""
        if self.auth_mode == "none" or self.credential_location.state is McpCredentialState.NOT_STORED:
            return McpLogoutRoute.NOTHING_STORED
        return McpLogoutRoute.RESET

    def summary_lines(self) -> tuple[str, ...]:
        """Render the lines `add` prints after its first line: status, then tools or the next step.

        Returns:
            tuple[str, ...]: ``status``, then ``tools`` (connected) or ``next`` (not signed in), then
                ``auth: api_token`` for a connected token server.
        """
        status_line: str = f"status: {self.status.value}"
        if self.status is not McpServerStatus.CONNECTED:
            return (status_line, f"next: slo mcp login {self.name}")
        auth_lines: tuple[str, ...] = ("auth: api_token",) if self.auth_mode == "api_token" else ()
        return (status_line, f"tools: {self.tool_count}", *auth_lines)

    def detail_lines(self) -> tuple[str, ...]:
        """Render the `key: value` lines of `slo mcp get`, in a fixed order, without any secret value.

        ``last_error`` appears only when an error code is stored and the server is not waiting for login
        (that status stores none). ``next`` appears only for ``needs_login`` and ``reauth_required``.

        Returns:
            tuple[str, ...]: One line per fact.
        """
        location: McpCredentialLocationDAO = self.credential_location
        error_lines: tuple[str, ...] = (
            (f"last_error: {self.last_error_code}",)
            if self.last_error_code and self.status is not McpServerStatus.NEEDS_LOGIN
            else ()
        )
        next_lines: tuple[str, ...] = (
            (f"next: slo mcp login {self.name}",) if self.status in _STATUSES_THAT_NEED_LOGIN else ()
        )
        return (
            f"name: {self.name}",
            f"connector_id: {self.connector_id}",
            f"transport: {self.transport}",
            f"url: {self.url}",
            f"auth: {self.auth_mode}",
            f"status: {self.status.value}",
            *error_lines,
            f"tools: {self.tool_count}",
            f"credential_state: {location.state.value}",
            f"credential_store: {location.store}",
            f"credential_path: {location.database_path}",
            f"credential_key: connection_id={location.connection_id}",
            f"credential_lookup_order: {','.join(location.lookup_order)}",
            *next_lines,
        )

    @staticmethod
    def list_header() -> str:
        """Return the tab-separated header row of `slo mcp list`."""
        return "\t".join(_LIST_COLUMNS)

    def list_row(self) -> str:
        """Render this server as one tab-separated row of `slo mcp list` (presence only, never a token).

        Returns:
            str: ``name, transport, url, auth, status, tools, credentials`` joined by tabs.
        """
        return "\t".join(
            (
                self.name,
                self.transport,
                self.url,
                self.auth_mode,
                self.status.value,
                str(self.tool_count),
                self.credential_location.state.value,
            )
        )


class McpLoginOutcomeDAO(BaseModel):
    """What login did."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    server: McpServerViewDAO = Field(description="Server view after login.")
    result: Literal["signed_in", "connected_open", "already_ready"] = Field(description="What login did.")

    def output_lines(self) -> tuple[str, ...]:
        """Render the first line for this result, then the `get` lines of the server."""
        first_line_by_result: dict[str, str] = {
            "signed_in": f'Signed in to "{self.server.name}".',
            "connected_open": f'"{self.server.name}" needs no sign-in; connected.',
            "already_ready": f'"{self.server.name}" needs no sign-in; already connected.',
        }
        return (first_line_by_result[self.result], *self.server.detail_lines())


class McpLogoutOutcomeDAO(BaseModel):
    """What logout did."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    server: McpServerViewDAO = Field(description="Server view after logout.")
    result: Literal["signed_out", "nothing_stored"] = Field(description="What logout did.")

    def output_lines(self) -> tuple[str, ...]:
        """Render the one message for this result."""
        name: str = self.server.name
        if self.result == "signed_out":
            return (
                f'Signed out of "{name}". Tokens were removed from this machine. '
                "The server was not notified (MCP has no standard revoke).",
            )
        if self.server.auth_mode == "none":
            return (
                f'"{name}" needs no credentials; nothing to remove. '
                f"To stop using it: slo connector disconnect {self.server.connector_id}",
            )
        return (f'"{name}" is not signed in; nothing to remove.',)


class McpTokenInputDAO(BaseModel):
    """A static token supplied by the operator. In memory only; never stored as a header."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    token: Optional[str] = Field(
        default=None,
        repr=False,
        description="Bearer token taken from --header. None means: ask with the hidden prompt (--token-prompt). repr=False keeps it out of repr() and tracebacks.",
    )

    @classmethod
    def from_options(cls, *, headers: Sequence[str], token_prompt: bool) -> Optional["McpTokenInputDAO"]:
        """Parse the token options. Pure parsing: no I/O, nothing printed.

        Order: source conflict first, then each header in the order given (the first error wins),
        then the duplicate check.

        Args:
            headers (Sequence[str]): Every ``--header`` value as typed.
            token_prompt (bool): Whether ``--token-prompt`` was given.

        Returns:
            Optional[McpTokenInputDAO]: ``None`` when neither option is given.

        Raises:
            ConnectorConfigError: ``mcp_token_source_conflict``, ``mcp_header_invalid``,
                ``mcp_header_unsupported`` or ``mcp_header_duplicate``. Messages carry the code only.
        """
        if headers and token_prompt:
            raise ConnectorConfigError("mcp_token_source_conflict")
        if token_prompt:
            return cls()
        if not headers:
            return None
        tokens: list[str] = [cls._token_from_header(header=header) for header in headers]
        if len(tokens) > 1:
            raise ConnectorConfigError("mcp_header_duplicate")
        return cls(token=tokens[0])

    def auth_callbacks(self, *, prompt_callbacks: Optional[AuthCallbacksProtocol]) -> AuthCallbacksProtocol:
        """Return callbacks that supply the token: the held token, else the hidden prompt.

        Args:
            prompt_callbacks (Optional[AuthCallbacksProtocol]): The hidden-prompt owner, used only when
                no token is held.

        Returns:
            AuthCallbacksProtocol: ``McpProvidedTokenCallbacks`` when a token is held, else ``prompt_callbacks``.

        Raises:
            ConnectorConfigError: ``interactive_input_requires_tty`` when no token is held and the caller
                supplied no prompt owner.
        """
        from src.connectors.mcp.server_service import McpProvidedTokenCallbacks

        if self.token is not None:
            return McpProvidedTokenCallbacks(token=self.token)
        if prompt_callbacks is None:
            raise ConnectorConfigError("interactive_input_requires_tty")
        return prompt_callbacks

    @staticmethod
    def _token_from_header(*, header: str) -> str:
        """Apply the header grammar to one ``--header`` value and return its token.

        Raises:
            ConnectorConfigError: ``mcp_header_invalid`` or ``mcp_header_unsupported``.
        """
        name, separator, value = header.partition(":")
        name = name.strip()
        if not separator or not name:
            raise ConnectorConfigError("mcp_header_invalid")
        if name.lower() != _AUTHORIZATION_HEADER_NAME:
            raise ConnectorConfigError("mcp_header_unsupported")
        parts: list[str] = value.split()
        if not parts or (len(parts) == 1 and parts[0].lower() == _BEARER_SCHEME):
            raise ConnectorConfigError("mcp_header_invalid")
        if len(parts) == 1:
            return parts[0]
        if len(parts) == 2 and parts[0].lower() == _BEARER_SCHEME:
            return parts[1]
        raise ConnectorConfigError("mcp_header_unsupported")
