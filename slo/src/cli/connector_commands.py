"""Typer parsing surface for connector lifecycle operations."""

from __future__ import annotations

from typing import Optional

import typer
from pydantic import BaseModel, ConfigDict, Field

from src.cli.connector_dispatch import (
    ConnectorDispatch,
    McpConnectOptionsDAO,
    ConnectorServiceFactory,
    ConnectorAuthCallbacksFactory,
)
from src.connectors.dao import ActionPolicyMode

__all__ = ["connector_app", "connect_command", "ConnectorCliDependenciesDAO"]


class ConnectorCliDependenciesDAO(BaseModel):
    """Optional embedding dependencies carried by Typer's invocation-local context.

    CLI embeddings may construct real services with an external HTTP transport and
    provide interactive input callbacks. No environment variable loads executable
    factories. Dispatch still owns each service's lifetime; absent values retain
    production defaults. Pass this object as Click ``obj`` for one invocation.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)
    service_factory: Optional[ConnectorServiceFactory] = Field(
        default=None, description="Builder for the real, command-owned connector service."
    )
    auth_callbacks_factory: Optional[ConnectorAuthCallbacksFactory] = Field(
        default=None, description="Interactive credential input provider for the embedding."
    )

    @classmethod
    def from_context(cls, *, context: typer.Context) -> ConnectorCliDependenciesDAO:
        """Read invocation-local dependencies without changing global CLI state."""
        return context.find_object(cls) or cls()


connector_app: typer.Typer = typer.Typer(
    name="connector",
    help="Connect and manage external account bindings.",
    add_completion=False,
    no_args_is_help=True,
)


@connector_app.command(name="status")
def status_command(ctx: typer.Context, connector_id: Optional[str] = typer.Argument(None)) -> None:
    """Show safe status for one connector or all stored bindings."""
    raise typer.Exit(
        code=ConnectorDispatch.status(
            connector_id=connector_id,
            service_factory=ConnectorCliDependenciesDAO.from_context(context=ctx).service_factory,
        )
    )


@connector_app.command(name="refresh")
def refresh_command(ctx: typer.Context, connector_id: str = typer.Argument(...)) -> None:
    """Refresh one connector's provider credentials."""
    raise typer.Exit(
        code=ConnectorDispatch.refresh(
            connector_id=connector_id,
            service_factory=ConnectorCliDependenciesDAO.from_context(context=ctx).service_factory,
        )
    )


@connector_app.command(name="disconnect")
def disconnect_command(ctx: typer.Context, connector_id: str = typer.Argument(...)) -> None:
    """Remove one connector binding without revoking shared provider credentials."""
    raise typer.Exit(
        code=ConnectorDispatch.disconnect(
            connector_id=connector_id,
            service_factory=ConnectorCliDependenciesDAO.from_context(context=ctx).service_factory,
        )
    )


policy_app: typer.Typer = typer.Typer(
    name="policy",
    help="Manage local connector action policies.",
    add_completion=False,
    no_args_is_help=True,
)


@policy_app.command(name="set")
def policy_set_command(
    connector_id: str = typer.Argument(...),
    action_id: str = typer.Argument(...),
    mode: ActionPolicyMode = typer.Argument(...),
) -> None:
    """Set the local policy for one connector action."""
    raise typer.Exit(
        code=ConnectorDispatch.policy_set(connector_id=connector_id, action_id=action_id, mode=mode)
    )


@policy_app.command(name="list")
def policy_list_command(connector_id: Optional[str] = typer.Argument(None)) -> None:
    """List local policies for one connector or all stored connectors."""
    raise typer.Exit(code=ConnectorDispatch.policy_list(connector_id=connector_id))


connector_app.add_typer(policy_app, name="policy")


@connector_app.command(name="revoke")
def revoke_command(
    ctx: typer.Context,
    connector_id: str = typer.Argument(...),
    revoke_shared: bool = typer.Option(False, "--revoke-shared", help="Revoke the shared provider account."),
) -> None:
    """Revoke provider credentials and remove the requested connector binding."""
    raise typer.Exit(
        code=ConnectorDispatch.revoke(
            connector_id=connector_id,
            revoke_shared=revoke_shared,
            service_factory=ConnectorCliDependenciesDAO.from_context(context=ctx).service_factory,
        )
    )


def connect_command(
    ctx: typer.Context,
    connector_id: str = typer.Argument(...),
    adapter: Optional[str] = typer.Option(
        None, "--adapter", help="Trusted adapter reference as pkg.mod:Class."
    ),
    auth_method: Optional[str] = typer.Option(None, "--auth-method"),
    scopes: Optional[str] = typer.Option(None, "--scopes", help="Comma-separated provider scopes."),
    accept_experimental_risk: bool = typer.Option(False, "--accept-experimental-risk"),
    force_reauth: bool = typer.Option(False, "--force-reauth"),
    mcp_stdio: Optional[str] = typer.Option(
        None, "--mcp-stdio", help="Trusted local MCP server executable (stdio transport)."
    ),
    mcp_arg: Optional[list[str]] = typer.Option(
        None, "--mcp-arg", help="One secret-free stdio argument; repeat in command order."
    ),
    mcp_cwd: Optional[str] = typer.Option(None, "--mcp-cwd", help="Working directory for the stdio server."),
    mcp_http: Optional[str] = typer.Option(None, "--mcp-http", help="HTTPS MCP resource URL."),
    mcp_auth: str = typer.Option(
        "none", "--mcp-auth", help="MCP authentication: none, api_token or oauth_mcp."
    ),
    mcp_read_action: Optional[list[str]] = typer.Option(
        None, "--mcp-read-action", help="Upstream tool declared read-only; repeat for more tools."
    ),
    mcp_name_map: Optional[list[str]] = typer.Option(
        None, "--mcp-name-map", help="Explicit upstream=action_id mapping; repeat for more tools."
    ),
    mcp_scope: Optional[list[str]] = typer.Option(
        None,
        "--mcp-scope",
        help="action_id=scope[,scope...] accepted scope set; repeat an action for alternative sets.",
    ),
) -> None:
    """Authenticate a connector and persist its provider binding."""
    raise typer.Exit(
        code=ConnectorDispatch.connect(
            connector_id=connector_id,
            adapter_reference=adapter,
            auth_method=auth_method,
            scopes=scopes,
            acknowledged_risk=accept_experimental_risk,
            force_reauth=force_reauth,
            service_factory=ConnectorCliDependenciesDAO.from_context(context=ctx).service_factory,
            auth_callbacks_factory=ConnectorCliDependenciesDAO.from_context(
                context=ctx
            ).auth_callbacks_factory,
            mcp_options=McpConnectOptionsDAO(
                stdio_command=mcp_stdio,
                stdio_args=tuple(mcp_arg or ()),
                stdio_cwd=mcp_cwd,
                http_url=mcp_http,
                auth_mode=mcp_auth,
                read_only_upstream_tools=tuple(mcp_read_action or ()),
                name_map_entries=tuple(mcp_name_map or ()),
                scope_entries=tuple(mcp_scope or ()),
            ),
        )
    )
