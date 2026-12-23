"""Connector list modal: one row per connector, keyboard actions on the highlighted row."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, Input, Static

from src.auth.browser_host import BrowserHost
from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.dao import ConnectRequestDAO, ConnectionStatusDAO, DisconnectResultDAO
from src.connectors.errors import ConnectorError
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.service import ConnectorService
from src.tui.authentication.widgets.authorization_link import AuthorizationLink

__all__ = ["ConnectorConnectScreen", "ConnectorListRowDAO"]

ConnectorRowState = Literal["connected", "reauth_required", "not_connected", "unavailable"]
DestructiveConnectorAction = Literal["disconnect", "revoke"]

_STATE_LABELS: dict[ConnectorRowState, str] = {
    "connected": "Connected",
    "reauth_required": "Needs sign-in",
    "not_connected": "Not connected",
    "unavailable": "Unavailable",
}
_STATE_HINTS: dict[ConnectorRowState, str] = {
    "connected": "enter reconnect · r refresh · d disconnect · x revoke · esc close",
    "reauth_required": "enter sign in again · r refresh · d disconnect · x revoke · esc close",
    "not_connected": "enter connect · esc close",
    "unavailable": "esc close",
}
_OPERATION_RUNNING_HINT: str = "working… esc cancel"
_DESTRUCTIVE_ACTION_KEYS: dict[DestructiveConnectorAction, str] = {"disconnect": "d", "revoke": "x"}
_DESTRUCTIVE_ACTION_QUESTIONS: dict[DestructiveConnectorAction, str] = {
    "disconnect": "Disconnect {name} from Slo?",
    "revoke": "Attempt remote revocation of {name} and disconnect?",
}
_TELEGRAM_BOT_ID: str = "telegram_bot"
_TELEGRAM_BOT_REVOCATION_GUIDANCE: str = "Rotate the bot token with BotFather."


class ConnectorListRowDAO(BaseModel):
    """One rendered connector row derived from a credential-free connection status."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    connector_id: str = Field(description="Canonical connector identifier used as the row key.")
    display_name: str = Field(description="Human-readable connector name shown in the first column.")
    state: ConnectorRowState = Field(description="Connection state that selects the label and key hints.")
    account_label: str = Field(default="", description="Connected account label, empty when not connected.")
    unavailable_reason: Optional[str] = Field(
        default=None, description="Safe eligibility reason shown when the connector cannot be used."
    )

    @classmethod
    def from_status(cls, *, status: ConnectionStatusDAO) -> "ConnectorListRowDAO":
        """Project a service status into the row the list renders."""
        state: ConnectorRowState
        if status.blocked_reason is not None:
            state = "unavailable"
        elif status.status == "needs_login":
            state = "reauth_required"  # same operator action: sign in; shares its label and key hints
        else:
            state = status.status
        return cls(
            connector_id=status.connector_id,
            display_name=status.display_name or status.connector_id,
            state=state,
            account_label=status.account_label or "",
            unavailable_reason=status.blocked_reason,
        )

    @classmethod
    def not_yet_connected(cls, *, connector_id: str) -> "ConnectorListRowDAO":
        """Build the row for a custom connector target that has never been persisted."""
        return cls(connector_id=connector_id, display_name=connector_id, state="not_connected")

    @property
    def state_label(self) -> str:
        """Return the operator-facing status column text."""
        return _STATE_LABELS[self.state]

    @property
    def key_hints(self) -> str:
        """Return the keys that act on this row."""
        return _STATE_HINTS[self.state]

    @property
    def is_connected(self) -> bool:
        """Whether lifecycle actions on an existing connection apply to this row."""
        return self.state in {"connected", "reauth_required"}


class _ScreenAuthCallbacks(AuthCallbacksProtocol):
    """Publish authorization and collect interruptible input through the sign-in panel."""

    def __init__(self, *, screen: "ConnectorConnectScreen") -> None:
        """Bind callbacks to their mounted screen."""
        self._screen: ConnectorConnectScreen = screen

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Show the authorization link and provider instructions without opening a browser."""
        del is_graphical_host
        self._screen.publish_authorization(
            authorize_url=presentation.authorize_url, instructions=presentation.instructions
        )

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Collect a secret through the masked sign-in input."""
        del field_name
        return await self._screen.request_sign_in_input(prompt_label=prompt_label, secret=True)

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Collect ordinary adapter input through the sign-in input."""
        del field_name
        return await self._screen.request_sign_in_input(
            prompt_label=prompt_label, secret=False, default=default
        )

    async def wait_for_manual_response(self) -> str:
        """Wait for a pasted OAuth redirect URL when the browser cannot reach the loopback."""
        return await self._screen.request_sign_in_input(
            prompt_label="Paste the full redirect URL from the browser", secret=False
        )


class ConnectorConnectScreen(ModalScreen[None]):
    """List connectors and run connect, refresh, disconnect or revoke on the highlighted one."""

    CSS_PATH = "connect_screen.tcss"
    BINDINGS = [
        Binding("escape", "cancel_or_close", "Close"),
        Binding("r", "refresh_connector", "Refresh"),
        Binding("d", "disconnect_connector", "Disconnect"),
        Binding("x", "revoke_connector", "Revoke"),
    ]

    def __init__(
        self,
        *,
        service: ConnectorService,
        connector_id: Optional[str] = None,
        adapter_reference: Optional[str] = None,
        owns_service: bool,
        browser_host: Optional[BrowserHost] = None,
    ) -> None:
        """Capture the connector service, the preselected connector and service ownership.

        Args:
            service (ConnectorService): Application service used for every lifecycle action.
            connector_id (Optional[str]): Connector highlighted when the list opens.
            adapter_reference (Optional[str]): Trusted ``pkg.mod:Class`` for a not-yet-persisted
                custom ``connector_id``; adds that connector to the list.
            owns_service (bool): Whether unmount closes the injected service.
            browser_host (Optional[BrowserHost]): Host used for connector browser eligibility.
        """
        super().__init__()
        self._service: ConnectorService = service
        self._target_connector_id: Optional[str] = connector_id
        self._target_adapter_reference: Optional[str] = adapter_reference
        self._owns_service: bool = owns_service
        self._browser_host: BrowserHost = browser_host or BrowserHost.current()
        self._rows: dict[str, ConnectorListRowDAO] = {}
        self._pending_destructive_action: Optional[tuple[DestructiveConnectorAction, str]] = None
        self._active_connector_operation: Optional[asyncio.Task[None]] = None
        self._sign_in_inputs: asyncio.Queue[str] = asyncio.Queue()
        self._connector_screen_unmounting: bool = False

    def compose(self) -> ComposeResult:
        """Build the connector list, the hidden sign-in panel, a status line and key hints."""
        with Vertical(id="connector-modal-body"):
            yield Static("Connectors", classes="connector-title")
            yield DataTable(id="connector-list", cursor_type="row")
            with Vertical(id="connector-auth-panel"):
                yield AuthorizationLink(text="", id="connector-authorize-link", classes="connector-url")
                yield Input(id="connector-input")
            yield Static("", id="connector-status", classes="connector-status")
            yield Static("", id="connector-hints", classes="connector-hints")

    async def on_mount(self) -> None:
        """Load connector rows, highlight the requested connector and focus the list."""
        connector_table: DataTable[str] = self._connector_table()
        connector_table.add_columns("Connector", "Status", "Account")
        self._hide_sign_in_panel()
        await self._reload_connector_rows()
        self._highlight_connector(connector_id=self._target_connector_id)
        self._announce_unknown_target()
        connector_table.focus()

    @on(DataTable.RowHighlighted, "#connector-list")
    def on_connector_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Show the keys that apply to the newly highlighted connector."""
        del event
        self._pending_destructive_action = None
        self._show_key_hints()

    @on(DataTable.RowSelected, "#connector-list")
    def on_connector_row_selected(self, event: DataTable.RowSelected) -> None:
        """Connect, or sign in again to, the connector chosen with Enter."""
        del event
        selected_row: Optional[ConnectorListRowDAO] = self._highlighted_row()
        if selected_row is None:
            return
        if selected_row.state == "unavailable":
            self._show_status(
                message=f"{selected_row.display_name} is not available: {selected_row.unavailable_reason}"
            )
            return
        if self._service.is_hidden_legacy_connector(connector_id=selected_row.connector_id):
            self._show_status(
                message=(
                    f"{selected_row.display_name} is retired. Existing connections remain manageable; "
                    "new Telegram connections use Telegram Bot."
                )
            )
            return
        self._start_connector_operation(operation=self._connect_connector(row=selected_row))

    @on(Input.Submitted, "#connector-input")
    def on_sign_in_input_submitted(self, event: Input.Submitted) -> None:
        """Deliver a pasted redirect URL or adapter answer to the waiting sign-in."""
        self._sign_in_inputs.put_nowait(event.value)
        event.input.value = ""

    def action_refresh_connector(self) -> None:
        """Refresh the highlighted connection's credentials."""
        connected_row: Optional[ConnectorListRowDAO] = self._highlighted_connected_row()
        if connected_row is not None:
            self._start_connector_operation(operation=self._refresh_connector(row=connected_row))

    def action_disconnect_connector(self) -> None:
        """Disconnect the highlighted connection after a repeated key press."""
        self._confirm_then_run_destructive_action(action="disconnect")

    def action_revoke_connector(self) -> None:
        """Revoke the highlighted connection at the provider after a repeated key press."""
        self._confirm_then_run_destructive_action(action="revoke")

    async def action_cancel_or_close(self) -> None:
        """Cancel a running sign-in or action; close the list when nothing is running."""
        if self._is_operation_running():
            await self._cancel_active_operation()
            self._hide_sign_in_panel()
            self._show_status(message="Cancelled.")
            self._show_key_hints()
            return
        self.dismiss(None)

    def publish_authorization(self, *, authorize_url: str, instructions: str) -> None:
        """Show the provider sign-in link and its instructions in the sign-in panel."""
        self.query_one("#connector-authorize-link", AuthorizationLink).show(url=authorize_url)
        self._show_status(message=instructions)

    async def request_sign_in_input(
        self, *, prompt_label: str, secret: bool, default: Optional[str] = None
    ) -> str:
        """Ask for one sign-in value in the panel input and return what the user submits."""
        sign_in_input: Input = self.query_one("#connector-input", Input)
        sign_in_input.placeholder = prompt_label
        sign_in_input.password = secret
        sign_in_input.value = default or ""
        sign_in_input.focus()
        return await self._sign_in_inputs.get()

    async def _connect_connector(self, *, row: ConnectorListRowDAO) -> None:
        """Sign in through the provider and show the resulting connection in the list."""
        adapter_reference: Optional[str] = self._adapter_reference_for(connector_id=row.connector_id)
        self._show_sign_in_panel()
        self._show_status(message=f"Signing in to {row.display_name}…")
        try:
            connection_status: ConnectionStatusDAO = await self._service.connect(
                request=ConnectRequestDAO(connector_id=row.connector_id, adapter_reference=adapter_reference),
                callbacks=_ScreenAuthCallbacks(screen=self),
            )
        finally:
            self._hide_sign_in_panel()
        await self._reload_connector_rows()
        self._show_status(message=f"{row.display_name}: connected — {connection_status.account_label or '-'}")

    async def _refresh_connector(self, *, row: ConnectorListRowDAO) -> None:
        """Rotate the highlighted connection's access token."""
        await self._service.refresh(connector_id=row.connector_id)
        await self._reload_connector_rows()
        self._show_status(message=f"{row.display_name}: refreshed")

    async def _disconnect_connector(self, *, row: ConnectorListRowDAO, revoke_remote: bool) -> None:
        """Remove the local connection, revoking it at the provider when requested."""
        disconnect_result: DisconnectResultDAO = await self._service.disconnect(
            connector_id=row.connector_id, revoke_remote=revoke_remote, revoke_shared_account=False
        )
        await self._reload_connector_rows()
        self._show_status(
            message=self._build_disconnect_status(
                row=row,
                revoke_remote=revoke_remote,
                remote_revoked=disconnect_result.remote_revoked,
                local_cleanup_completed=disconnect_result.local_cleanup_completed,
            )
        )

    @staticmethod
    def _build_disconnect_status(
        *,
        row: ConnectorListRowDAO,
        revoke_remote: bool,
        remote_revoked: bool,
        local_cleanup_completed: bool,
    ) -> str:
        """Describe provider revocation and local cleanup as independent outcomes."""
        if not local_cleanup_completed:
            return ConnectorConnectScreen._build_incomplete_cleanup_status(
                row=row, revoke_remote=revoke_remote, remote_revoked=remote_revoked
            )
        if not revoke_remote:
            return f"{row.display_name}: disconnected"
        if remote_revoked:
            return f"{row.display_name}: revoked and disconnected"
        if row.connector_id == _TELEGRAM_BOT_ID:
            return (
                f"{row.display_name}: disconnected locally; bot token was not revoked. "
                f"{_TELEGRAM_BOT_REVOCATION_GUIDANCE}"
            )
        return f"{row.display_name}: disconnected locally; remote revocation was not completed."

    @staticmethod
    def _build_incomplete_cleanup_status(
        *, row: ConnectorListRowDAO, revoke_remote: bool, remote_revoked: bool
    ) -> str:
        """Report disabled local state without hiding the independent provider revocation result."""
        if not revoke_remote:
            return f"{row.display_name}: cleanup incomplete; the connection stays disabled."
        if remote_revoked:
            return f"{row.display_name}: revoked at the provider, but local cleanup is incomplete."
        if row.connector_id == _TELEGRAM_BOT_ID:
            return (
                f"{row.display_name}: bot token was not revoked; local cleanup is incomplete. "
                f"{_TELEGRAM_BOT_REVOCATION_GUIDANCE}"
            )
        return f"{row.display_name}: remote revocation was not completed; local cleanup is incomplete."

    @staticmethod
    def _build_destructive_action_question(
        *, action: DestructiveConnectorAction, row: ConnectorListRowDAO
    ) -> str:
        """Warn that Bot API credentials need manual BotFather rotation before local removal."""
        if action == "revoke" and row.connector_id == _TELEGRAM_BOT_ID:
            return (
                "Remove Telegram Bot from Slo? Slo cannot revoke its Bot API token. "
                f"{_TELEGRAM_BOT_REVOCATION_GUIDANCE}"
            )
        return _DESTRUCTIVE_ACTION_QUESTIONS[action].format(name=row.display_name)

    def _confirm_then_run_destructive_action(self, *, action: DestructiveConnectorAction) -> None:
        """Ask for a second key press before disconnecting or revoking the highlighted connection."""
        connected_row: Optional[ConnectorListRowDAO] = self._highlighted_connected_row()
        if connected_row is None:
            return
        requested_action: tuple[DestructiveConnectorAction, str] = (action, connected_row.connector_id)
        if self._pending_destructive_action != requested_action:
            self._pending_destructive_action = requested_action
            question: str = self._build_destructive_action_question(action=action, row=connected_row)
            self._show_status(
                message=f"{question} — press {_DESTRUCTIVE_ACTION_KEYS[action]} again to confirm"
            )
            return
        self._pending_destructive_action = None
        self._start_connector_operation(
            operation=self._disconnect_connector(row=connected_row, revoke_remote=action == "revoke")
        )

    def _start_connector_operation(self, *, operation: Coroutine[Any, Any, None]) -> None:
        """Run one lifecycle operation at a time, reporting connector errors on the status line."""
        if self._is_operation_running():
            operation.close()
            self._show_status(message="A connector operation is already running.")
            return
        self._show_key_hints(override=_OPERATION_RUNNING_HINT)
        self._active_connector_operation = asyncio.create_task(
            self._run_reporting_errors(operation=operation), name="connector-screen-operation"
        )

    async def _run_reporting_errors(self, *, operation: Coroutine[Any, Any, None]) -> None:
        """Await an operation and turn failures into safe status messages."""
        try:
            await operation
        except ConnectorError as error:
            self._show_status(message=f"Connector error: {error.error_code or type(error).__name__}")
        except Exception as error:
            self._show_status(message=f"Connector operation failed: {type(error).__name__}")
        finally:
            if self._active_connector_operation is asyncio.current_task():
                self._active_connector_operation = None
            if not self._connector_screen_unmounting:
                self._show_key_hints()

    async def _reload_connector_rows(self) -> None:
        """Rebuild the list from the service, keeping the highlighted connector."""
        highlighted_row: Optional[ConnectorListRowDAO] = self._highlighted_row()
        statuses: list[ConnectionStatusDAO] = await self._service.list_connector_statuses()
        self._rows = {
            status.connector_id: ConnectorListRowDAO.from_status(status=status) for status in statuses
        }
        self._add_custom_target_row()
        connector_table: DataTable[str] = self._connector_table()
        connector_table.clear()
        for row in self._rows.values():
            connector_table.add_row(
                row.display_name, row.state_label, row.account_label, key=row.connector_id
            )
        self._highlight_connector(connector_id=highlighted_row.connector_id if highlighted_row else None)

    def _add_custom_target_row(self) -> None:
        """List a selected custom or hidden legacy connector before any connection is persisted."""
        if self._target_connector_id is None:
            return
        if self._target_adapter_reference is not None:
            self._rows.setdefault(
                self._target_connector_id,
                ConnectorListRowDAO.not_yet_connected(connector_id=self._target_connector_id),
            )
            return
        if not self._service.is_hidden_legacy_connector(connector_id=self._target_connector_id):
            return
        connector_descriptor = self._service.get_connector_descriptor(connector_id=self._target_connector_id)
        self._rows.setdefault(
            self._target_connector_id,
            ConnectorListRowDAO(
                connector_id=connector_descriptor.connector_id,
                display_name=connector_descriptor.display_name,
                state="not_connected",
            ),
        )

    def _highlight_connector(self, *, connector_id: Optional[str]) -> None:
        """Move the list cursor to a connector row when it exists."""
        if connector_id not in self._rows:
            return
        connector_table: DataTable[str] = self._connector_table()
        connector_table.move_cursor(row=connector_table.get_row_index(connector_id))

    def _announce_unknown_target(self) -> None:
        """Tell the user when the /connect argument names no listed connector."""
        if self._target_connector_id is not None and self._target_connector_id not in self._rows:
            self._show_status(message=f"Unknown connector: {self._target_connector_id}")

    def _adapter_reference_for(self, *, connector_id: str) -> Optional[str]:
        """Return the custom adapter reference supplied for the target connector only."""
        return self._target_adapter_reference if connector_id == self._target_connector_id else None

    def _highlighted_row(self) -> Optional[ConnectorListRowDAO]:
        """Return the row under the list cursor, if the list has rows."""
        connector_table: DataTable[str] = self._connector_table()
        if connector_table.row_count == 0:
            return None
        row_key, _column_key = connector_table.coordinate_to_cell_key(connector_table.cursor_coordinate)
        return self._rows.get(str(row_key.value))

    def _highlighted_connected_row(self) -> Optional[ConnectorListRowDAO]:
        """Return the highlighted row when it has a connection, otherwise explain why not."""
        highlighted_row: Optional[ConnectorListRowDAO] = self._highlighted_row()
        if highlighted_row is None or not highlighted_row.is_connected:
            self._show_status(message="Connect this connector first (enter).")
            return None
        return highlighted_row

    def _is_operation_running(self) -> bool:
        """Whether a lifecycle operation is still in flight."""
        return self._active_connector_operation is not None and not self._active_connector_operation.done()

    async def _cancel_active_operation(self) -> None:
        """Cancel and join the in-flight operation so its callback listener closes."""
        active_operation: Optional[asyncio.Task[None]] = self._active_connector_operation
        if active_operation is not None and not active_operation.done():
            active_operation.cancel()
            await asyncio.gather(active_operation, return_exceptions=True)

    def _show_sign_in_panel(self) -> None:
        """Reveal the sign-in link and paste field for an in-flight connect."""
        self.query_one("#connector-auth-panel").display = True

    def _hide_sign_in_panel(self) -> None:
        """Hide and reset the sign-in link and paste field unless the screen is going away."""
        if self._connector_screen_unmounting:
            return
        self.query_one("#connector-authorize-link", AuthorizationLink).show(url="")
        self.query_one("#connector-auth-panel").display = False
        self._sign_in_inputs = asyncio.Queue()
        self._connector_table().focus()

    def _show_key_hints(self, *, override: Optional[str] = None) -> None:
        """Show the keys for the highlighted row, or a fixed hint while an operation runs."""
        highlighted_row: Optional[ConnectorListRowDAO] = self._highlighted_row()
        default_hints: str = highlighted_row.key_hints if highlighted_row else "esc close"
        self.query_one("#connector-hints", Static).update(override or default_hints)

    def _show_status(self, *, message: str) -> None:
        """Update the status line with fixed or service-redacted text."""
        self.query_one("#connector-status", Static).update(message)

    def _connector_table(self) -> DataTable[str]:
        """Return the mounted connector list."""
        return self.query_one("#connector-list", DataTable)

    async def on_unmount(self) -> None:
        """Join any running operation and close the service only when this modal owns it."""
        if self._connector_screen_unmounting:
            return
        self._connector_screen_unmounting = True
        await self._cancel_active_operation()
        if self._owns_service:
            await self._service.close()
