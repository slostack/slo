"""Runtime and output ownership for ``slo mcp`` commands (spec 121)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Optional

import typer
from typer._click.core import Command as ClickCommand
from typer._click.core import Context as ClickContext
from typer.core import TyperGroup

from src.cli.connector_dispatch import (
    EXIT_OK,
    ConnectorAuthCallbacksFactory,
    ConnectorDispatch,
    ConnectorServiceFactory,
    TerminalAuthCallbacks,
)
from src.connectors.errors import ConnectorConfigError, ConnectorError
from src.connectors.mcp.server import (
    EMPTY_SERVER_LIST_TEXT,
    McpLoginOutcomeDAO,
    McpLogoutOutcomeDAO,
    McpServerViewDAO,
    McpTokenInputDAO,
)
from src.connectors.mcp.server_service import McpServerService
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.service import ConnectorService

__all__ = ["McpDispatch"]


class McpDispatch:
    """Run one MCP server operation and map its safe outcome to an exit code."""

    @classmethod
    def add(
        cls,
        *,
        name: str,
        transport: str,
        url: str,
        headers: Sequence[str] = (),
        token_prompt: bool = False,
        service_factory: Optional[ConnectorServiceFactory] = None,
        auth_callbacks_factory: Optional[ConnectorAuthCallbacksFactory] = None,
    ) -> int:
        """Add one MCP server and print what was saved.

        Parses the token options before any I/O, then prints ``Added MCP server "<name>" (connector_id: <id>)``
        and the view's summary lines. Exit 0 only when a server was saved; every error goes through
        ``ConnectorDispatch.report_error``. Never prints, logs or echoes a header or token.

        Args:
            name (str): Server name as typed.
            transport (str): CLI transport word.
            url (str): MCP resource URL.
            headers (Sequence[str]): Every ``--header`` value.
            token_prompt (bool): Whether ``--token-prompt`` was given.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.
            auth_callbacks_factory (Optional[ConnectorAuthCallbacksFactory]): Hidden-prompt provider. Defaults
                to ``TerminalAuthCallbacks``.

        Returns:
            int: Safe CLI exit code.
        """
        try:
            token_input: Optional[McpTokenInputDAO] = McpTokenInputDAO.from_options(
                headers=headers, token_prompt=token_prompt
            )
        except ConnectorError as error:
            return ConnectorDispatch.report_error(error=error)

        async def operation(connector_service: ConnectorService) -> int:
            """Add the server and print its first line and summary."""
            prompt_callbacks: AuthCallbacksProtocol = (
                auth_callbacks_factory() if auth_callbacks_factory is not None else TerminalAuthCallbacks()
            )
            view: McpServerViewDAO = await McpServerService(connector_service=connector_service).add(
                name=name,
                transport=transport,
                url=url,
                token_input=token_input,
                prompt_callbacks=prompt_callbacks,
            )
            typer.echo(message=f'Added MCP server "{view.name}" (connector_id: {view.connector_id})')
            for line in view.summary_lines():
                typer.echo(message=line)
            ConnectorDispatch.report_warnings(warnings=view.warnings)
            return EXIT_OK

        return ConnectorDispatch.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def get(cls, *, name: str, service_factory: Optional[ConnectorServiceFactory] = None) -> int:
        """Print the lines of one saved MCP server.

        Args:
            name (str): Server name as typed.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code; 2 when the server is unknown.
        """

        async def operation(connector_service: ConnectorService) -> int:
            """Read the view and print its own lines."""
            view: McpServerViewDAO = await McpServerService(connector_service=connector_service).get(
                name=name
            )
            for line in view.detail_lines():
                typer.echo(message=line)
            return EXIT_OK

        return ConnectorDispatch.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def list_servers(cls, *, service_factory: Optional[ConnectorServiceFactory] = None) -> int:
        """Print the header and one row per saved HTTP MCP server, or the empty-state text.

        Every view is built before the first line is printed, so a stored config that no longer
        validates fails the command with no partial table.

        Args:
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code.
        """

        async def operation(connector_service: ConnectorService) -> int:
            """Read every view, then print them."""
            views: list[McpServerViewDAO] = await McpServerService(
                connector_service=connector_service
            ).list_servers()
            if not views:
                typer.echo(message=EMPTY_SERVER_LIST_TEXT)
                return EXIT_OK
            typer.echo(message=McpServerViewDAO.list_header())
            for view in views:
                typer.echo(message=view.list_row())
            return EXIT_OK

        return ConnectorDispatch.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def login(
        cls,
        *,
        name: str,
        headers: Sequence[str] = (),
        token_prompt: bool = False,
        service_factory: Optional[ConnectorServiceFactory] = None,
        auth_callbacks_factory: Optional[ConnectorAuthCallbacksFactory] = None,
    ) -> int:
        """Sign in to one saved MCP server and print what happened, then the server's `get` lines.

        Parses the token options before any I/O. Never prints, logs or echoes a header or token.

        Args:
            name (str): Server name as typed.
            headers (Sequence[str]): Every ``--header`` value (a new token for a token server).
            token_prompt (bool): Whether ``--token-prompt`` was given (an explicit alias of the default prompt).
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.
            auth_callbacks_factory (Optional[ConnectorAuthCallbacksFactory]): Browser and prompt provider.
                Defaults to ``TerminalAuthCallbacks``.

        Returns:
            int: Safe CLI exit code.
        """
        try:
            token_input: Optional[McpTokenInputDAO] = McpTokenInputDAO.from_options(
                headers=headers, token_prompt=token_prompt
            )
        except ConnectorError as error:
            return ConnectorDispatch.report_error(error=error)

        async def operation(connector_service: ConnectorService) -> int:
            """Log in and print the outcome."""
            callbacks: AuthCallbacksProtocol = (
                auth_callbacks_factory() if auth_callbacks_factory is not None else TerminalAuthCallbacks()
            )
            outcome: McpLoginOutcomeDAO = await McpServerService(connector_service=connector_service).login(
                name=name, callbacks=callbacks, token_input=token_input
            )
            for line in outcome.output_lines():
                typer.echo(message=line)
            ConnectorDispatch.report_warnings(warnings=outcome.server.warnings)
            return EXIT_OK

        return ConnectorDispatch.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def logout(cls, *, name: str, service_factory: Optional[ConnectorServiceFactory] = None) -> int:
        """Remove the stored tokens of one saved MCP server and print what happened.

        Args:
            name (str): Server name as typed.
            service_factory (Optional[ConnectorServiceFactory]): Owned service builder. Defaults to the standard.

        Returns:
            int: Safe CLI exit code; 2 when the server is unknown.
        """

        async def operation(connector_service: ConnectorService) -> int:
            """Log out and print the outcome."""
            outcome: McpLogoutOutcomeDAO = await McpServerService(connector_service=connector_service).logout(
                name=name
            )
            for line in outcome.output_lines():
                typer.echo(message=line)
            return EXIT_OK

        return ConnectorDispatch.with_connector_service(operation=operation, service_factory=service_factory)

    @classmethod
    def help(cls, *, context: typer.Context, command: Optional[str]) -> int:
        """Print the group help, or the help of one command, exactly as ``--help`` renders it.

        Args:
            context (typer.Context): The ``help`` command's own context; its parent is the ``mcp`` group.
            command (Optional[str]): A command name, or ``None`` for the group help.

        Returns:
            int: 0 after printing; 2 with ``unknown_mcp_command`` when the name is not a command.
        """
        group_context: ClickContext = context.parent if context.parent is not None else context
        if command is None:
            typer.echo(message=group_context.get_help())
            return EXIT_OK
        group_command: ClickCommand = group_context.command
        found: Optional[ClickCommand] = (
            group_command.get_command(group_context, command)
            if isinstance(group_command, TyperGroup)
            else None
        )
        if found is None:
            return ConnectorDispatch.report_error(error=ConnectorConfigError("unknown_mcp_command"))
        command_context: ClickContext = found.make_context(
            info_name=command, args=[], parent=group_context, resilient_parsing=True
        )
        typer.echo(message=command_context.get_help())
        return EXIT_OK
