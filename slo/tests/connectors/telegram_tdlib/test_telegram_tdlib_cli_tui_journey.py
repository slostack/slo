"""CLI and TUI Telegram registration journeys through the real connector surfaces."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

import pytest

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.connectors.dao import (
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
)
from src.connectors.service import ConnectorService
from src.tui.app import SloTUI
from src.tui.connectors.connect_screen import ConnectorConnectScreen, ConnectorListRowDAO


def _build_session(*, workdir: Path) -> SloAgentSession:
    """Build a real TUI session whose unused model is replaced at the LLM boundary."""
    agent: SloAgent = SloAgent(
        llm=FauxChatModel(responses=[FauxChatModel.assistant_message(content="unused")]),
        cwd=str(workdir),
        tools=[],
    )
    return SloAgentSession(
        agent=agent,
        workdir=workdir,
        session_id="telegram-connect-pilot",
        enable_history=False,
    )


async def test_tui_explains_telegram_tdlib_retirement_without_native_authentication(
    tmp_path: Path,
) -> None:
    """WHEN a user selects legacy TDLib, THEN the modal directs new connects to Telegram Bot."""
    connectors_dir: Path = tmp_path / "connectors"
    telegram_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    app: SloTUI = SloTUI(
        session=_build_session(workdir=tmp_path),
        connector_service_factory=lambda: telegram_service,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        if not isinstance(app.screen, ConnectorConnectScreen):
            await pilot.press("escape")
            await pilot.pause()
        assert app._input is not None
        app._input.load_text("/connect telegram_tdlib")
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ConnectorConnectScreen)
        screen: ConnectorConnectScreen = app.screen
        highlighted_row: Optional[ConnectorListRowDAO] = screen._highlighted_row()
        assert highlighted_row is not None
        assert highlighted_row.connector_id == "telegram_tdlib"

        await pilot.press("enter")
        await pilot.pause()
        status_text: str = str(screen.query_one("#connector-status").render())
        assert "retired" in status_text.lower()
        assert "Telegram Bot" in status_text
        assert "Telegram phone number" not in status_text
        assert not (connectors_dir / "connectors.db").exists()

    await telegram_service.close()


def test_cli_explains_telegram_tdlib_retirement_without_opening_connector_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHEN CLI connect targets retired TDLib, THEN show Bot API guidance without database work."""
    from typer.testing import CliRunner

    from src.cli.app import app as cli_app

    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    cli_result = CliRunner().invoke(cli_app, ["connect", "telegram_tdlib"])

    assert cli_result.exit_code == 4
    assert "Telegram TDLib is retired" in cli_result.output
    assert "Telegram Bot" in cli_result.output
    assert "TDLIB_API_ID" not in cli_result.output
    assert not (connectors_dir / "connectors.db").exists()


async def test_telegram_tdlib_lifecycle_cli_preserves_existing_legacy_status_and_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHEN CLI lifecycle commands target stored TDLib state, THEN it stays manageable and cleans locally."""
    from typer.testing import CliRunner

    from src.cli.app import app as cli_app

    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service._open_repository()
    connection_id: str = str(uuid4())
    created_at: datetime = datetime.now(timezone.utc)
    await service._repository.commit_connection_atomic(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="telegram",
            account_label="@legacy (+1***1234)",
            account_subject="123456789",
            auth_method=ConnectorAuthMethod.TDLIB_PHONE,
            status=ConnectorStatus.CONNECTED,
            granted_scopes=("telegram.read", "telegram.send"),
            created_at=created_at,
            updated_at=created_at,
        ),
        credential=ProviderCredentialDAO(session_key="legacy-session-key"),
        binding=ConnectorBindingDAO(
            connector_id="telegram_tdlib",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            created_at=created_at,
            updated_at=created_at,
        ),
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    legacy_session_dir: Path = connectors_dir / "sessions" / "telegram" / connection_id
    legacy_session_dir.mkdir(parents=True)
    legacy_session_dir.joinpath("legacy.marker").write_text("existing session", encoding="utf-8")
    await service.close()

    runner = CliRunner()
    async with asyncio.timeout(30.0):
        status_result = await asyncio.to_thread(
            runner.invoke, cli_app, ["connector", "status", "telegram_tdlib"]
        )
        disconnect_result = await asyncio.to_thread(
            runner.invoke, cli_app, ["connector", "disconnect", "telegram_tdlib"]
        )

    assert status_result.exit_code == 0, status_result.output
    assert "telegram_tdlib" in status_result.output and "connected" in status_result.output
    assert disconnect_result.exit_code == 0, disconnect_result.output
    assert not legacy_session_dir.exists()
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        assert database.execute("SELECT count(*) FROM provider_connections").fetchone() == (0,)
