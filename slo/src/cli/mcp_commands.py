"""Typer parsing surface for ``slo mcp`` (spec 121). Pure parsing: runtime and output live in ``McpDispatch``."""

from __future__ import annotations

from typing import Optional

import typer

from src.cli.connector_commands import ConnectorCliDependenciesDAO
from src.cli.mcp_dispatch import McpDispatch

__all__ = [
    "mcp_app",
    "add_command",
    "get_command",
    "list_command",
    "login_command",
    "logout_command",
    "help_command",
]

mcp_app: typer.Typer = typer.Typer(
    name="mcp", help="Add and manage MCP servers.", add_completion=False, no_args_is_help=True
)


@mcp_app.command(name="add")
def add_command(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Server name, e.g. my-server."),
    url: str = typer.Argument(..., help="Streamable-HTTP MCP URL."),
    transport: str = typer.Option("http", "--transport", "-t", help="Only 'http' is supported."),
    header: Optional[list[str]] = typer.Option(
        None,
        "--header",
        "-H",
        help=(
            'Static token as "Authorization: Bearer <token>" (only this header). WARNING: the value is '
            "visible in `ps` and your shell history; prefer --token-prompt."
        ),
    ),
    token_prompt: bool = typer.Option(
        False,
        "--token-prompt",
        help="Ask for the token with a hidden prompt (needs a terminal). The safe way.",
    ),
) -> None:
    """Probe an MCP server and save it if it answers. Does not start OAuth. With a token, saves only if accepted.

    A token the server rejects (401 or 403) saves nothing and exits 3. For an OAuth-only server, run `add`
    without a token, then `slo mcp login <name>`.
    """
    dependencies: ConnectorCliDependenciesDAO = ConnectorCliDependenciesDAO.from_context(context=ctx)
    raise typer.Exit(
        code=McpDispatch.add(
            name=name,
            transport=transport,
            url=url,
            headers=tuple(header or ()),
            token_prompt=token_prompt,
            service_factory=dependencies.service_factory,
            auth_callbacks_factory=dependencies.auth_callbacks_factory,
        )
    )


@mcp_app.command(name="get")
def get_command(ctx: typer.Context, name: str = typer.Argument(..., help="Server name.")) -> None:
    """Show one MCP server, its status and where its credentials are looked up."""
    raise typer.Exit(
        code=McpDispatch.get(
            name=name, service_factory=ConnectorCliDependenciesDAO.from_context(context=ctx).service_factory
        )
    )


@mcp_app.command(name="list")
def list_command(ctx: typer.Context) -> None:
    """List saved MCP servers."""
    raise typer.Exit(
        code=McpDispatch.list_servers(
            service_factory=ConnectorCliDependenciesDAO.from_context(context=ctx).service_factory
        )
    )


@mcp_app.command(name="login")
def login_command(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Server name."),
    header: Optional[list[str]] = typer.Option(
        None,
        "--header",
        "-H",
        help=(
            'New token for a token server, as "Authorization: Bearer <token>". WARNING: visible in `ps` and '
            "shell history; prefer the default hidden prompt."
        ),
    ),
    token_prompt: bool = typer.Option(
        False, "--token-prompt", help="Hidden prompt (the default for token servers)."
    ),
) -> None:
    """Sign in to a saved MCP server (OAuth in a browser, or a token you provide)."""
    dependencies: ConnectorCliDependenciesDAO = ConnectorCliDependenciesDAO.from_context(context=ctx)
    raise typer.Exit(
        code=McpDispatch.login(
            name=name,
            headers=tuple(header or ()),
            token_prompt=token_prompt,
            service_factory=dependencies.service_factory,
            auth_callbacks_factory=dependencies.auth_callbacks_factory,
        )
    )


@mcp_app.command(name="logout")
def logout_command(ctx: typer.Context, name: str = typer.Argument(..., help="Server name.")) -> None:
    """Delete this machine's stored tokens for an MCP server. Keeps the server saved."""
    raise typer.Exit(
        code=McpDispatch.logout(
            name=name, service_factory=ConnectorCliDependenciesDAO.from_context(context=ctx).service_factory
        )
    )


@mcp_app.command(name="help")
def help_command(
    ctx: typer.Context,
    command: Optional[str] = typer.Argument(None, help="add, get, list, login, logout, help"),
) -> None:
    """Show help for `slo mcp` or one of its commands."""
    raise typer.Exit(code=McpDispatch.help(context=ctx, command=command))
