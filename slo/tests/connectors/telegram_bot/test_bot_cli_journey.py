"""CLI dispatch journeys through Telegram Bot authentication and lifecycle outcomes."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest

from src.cli.connector_dispatch import ConnectorDispatch, McpConnectOptionsDAO
from src.connectors.adapters.telegram_bot.adapter import TelegramBotConnectorAdapter
from src.connectors.adapters.telegram_bot.client import TelegramBotAPIClient
from src.connectors.registry import ConnectorRegistry
from src.connectors.service import ConnectorService
from tests.connectors.telegram_bot._bot_service import (
    SYNTHETIC_BOT_TOKEN,
    SyntheticTelegramBotAPI,
    build_bot_connector_service,
    build_synthetic_bot_http_transport,
)
from tests.connectors.telegram_bot.test_bot_adapter import ScriptedBotCallbacks


def _build_bot_service_factory(
    *, connectors_dir: Path, http_transport: httpx.AsyncBaseTransport
) -> ConnectorService:
    """Build the real connector service with a synthetic third-party HTTP transport."""
    telegram_bot_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    return build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_bot_adapter,
        http_transport=http_transport,
    )


def test_cli_dispatch_connect_refresh_and_revoke_keep_bot_token_private(
    tmp_path: Path,
) -> None:
    """Drive CLI dispatch with real SQLite and mock only the external Bot API HTTP boundary."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(
        bot_id=123456789, username="example_slo_bot"
    )
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )

    def service_factory() -> ConnectorService:
        """Build one owned CLI service using the test-owned provider HTTP transport."""
        return _build_bot_service_factory(connectors_dir=connectors_dir, http_transport=http_transport)

    connect_exit_code: int = ConnectorDispatch.connect(
        connector_id="telegram_bot",
        adapter_reference=None,
        auth_method=None,
        scopes=None,
        acknowledged_risk=False,
        force_reauth=False,
        mcp_options=McpConnectOptionsDAO(),
        service_factory=service_factory,
        auth_callbacks_factory=lambda: ScriptedBotCallbacks(bot_token=SYNTHETIC_BOT_TOKEN),
    )
    assert connect_exit_code == 0
    with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
        assert database_connection.execute("SELECT connector_id FROM connector_bindings").fetchone() == (
            "telegram_bot",
        )
        assert database_connection.execute(
            "SELECT provider_key, granted_scopes_json FROM provider_connections"
        ).fetchone() == ("telegram_bot", "[]")
        assert database_connection.execute(
            "SELECT access_token, refresh_token, session_key FROM provider_credentials"
        ).fetchone() == (SYNTHETIC_BOT_TOKEN, None, None)

    refresh_exit_code: int = ConnectorDispatch.refresh(
        connector_id="telegram_bot", service_factory=service_factory
    )
    assert refresh_exit_code == 0
    assert synthetic_bot_api.methods == ["getMe", "getMe"]

    revoke_exit_code: int = ConnectorDispatch.revoke(
        connector_id="telegram_bot", revoke_shared=False, service_factory=service_factory
    )
    assert revoke_exit_code == 0
    assert synthetic_bot_api.methods == ["getMe", "getMe"]
    with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
        assert database_connection.execute("SELECT COUNT(*) FROM provider_connections").fetchone() == (0,)
        assert database_connection.execute("SELECT COUNT(*) FROM provider_credentials").fetchone() == (0,)


def test_real_cli_commands_connect_refresh_and_revoke_bot(tmp_path: Path) -> None:
    """Exercise root Typer parsing, real service persistence and safe lifecycle output."""
    from typer.testing import CliRunner
    from src.cli.app import app
    from src.cli.connector_commands import ConnectorCliDependenciesDAO

    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789)
    transport: httpx.MockTransport = build_synthetic_bot_http_transport(synthetic_bot_api=synthetic_bot_api)
    dependencies: ConnectorCliDependenciesDAO = ConnectorCliDependenciesDAO(
        service_factory=lambda: _build_bot_service_factory(
            connectors_dir=connectors_dir, http_transport=transport
        ),
        auth_callbacks_factory=lambda: ScriptedBotCallbacks(),
    )
    runner: CliRunner = CliRunner()
    for arguments in (
        ["connect", "telegram_bot"],
        ["connector", "status", "telegram_bot"],
        ["connector", "refresh", "telegram_bot"],
        ["connector", "revoke", "telegram_bot"],
    ):
        result = runner.invoke(app=app, args=arguments, obj=dependencies)
        assert result.exit_code == 0, result.output
        assert SYNTHETIC_BOT_TOKEN not in result.output
    assert "telegram_bot_remote_revoke_unsupported" in result.output
    assert "Telegram Bot token was not revoked; rotate it with BotFather." in result.output
    assert synthetic_bot_api.methods == ["getMe", "getMe"]
    assert (connectors_dir / "connectors.db").stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
        assert database_connection.execute("SELECT COUNT(*) FROM provider_credentials").fetchone() == (0,)
