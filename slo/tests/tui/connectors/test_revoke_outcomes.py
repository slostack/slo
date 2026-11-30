"""Textual journeys proving connector revoke messages follow provider outcomes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from langchain_core.messages import AIMessage
from textual.pilot import Pilot
from textual.widgets import DataTable, Input, Static

import httpx

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.connectors.adapters.telegram_bot.adapter import TelegramBotConnectorAdapter
from src.connectors.adapters.telegram_bot.client import TelegramBotAPIClient
from src.connectors.registry import ConnectorRegistry
from src.connectors.service import ConnectorService
from src.tui.app import SloTUI
from src.tui.authentication.widgets.authorization_link import AuthorizationLink
from src.tui.connectors.connect_screen import ConnectorConnectScreen
from tests.connectors._fakes import StubIdentityProvider
from tests.connectors.telegram_bot._bot_service import (
    SYNTHETIC_BOT_TOKEN,
    SyntheticTelegramBotAPI,
    build_bot_connector_service,
    build_synthetic_bot_http_transport,
)

_FAKE_OAUTH_ADAPTER_REFERENCE: str = "tests.connectors._fakes:FakeOAuthConnector"


def _build_session(*, workdir: Path) -> SloAgentSession:
    """Build the real Slo session used to mount the connector modal."""
    agent: SloAgent = SloAgent(
        llm=FauxChatModel(responses=[AIMessage(content="unused")]), cwd=str(workdir), tools=[]
    )
    return SloAgentSession(agent=agent, workdir=workdir, session_id="connector-revoke-result-test")


def _connector_row(*, screen: ConnectorConnectScreen, connector_id: str) -> list[str]:
    """Read the visible cells for the connector keyed by its stable identifier."""
    connector_table: DataTable[str] = screen.query_one("#connector-list", DataTable)
    return [str(cell) for cell in connector_table.get_row(connector_id)]


async def _wait_for_authorize_url(*, screen: ConnectorConnectScreen, pilot: Pilot) -> str:
    """Wait until the real connector service publishes its OAuth authorization URL."""
    async with asyncio.timeout(10.0):
        while not screen.query_one("#connector-authorize-link", AuthorizationLink).url:
            await pilot.pause(delay=0.01)
    return screen.query_one("#connector-authorize-link", AuthorizationLink).url


async def _complete_fake_oauth(*, screen: ConnectorConnectScreen, pilot: Pilot) -> None:
    """Follow the local test identity-provider link and wait for connection persistence."""
    authorize_url: str = await _wait_for_authorize_url(screen=screen, pilot=pilot)
    async with aiohttp.ClientSession() as http_session:
        async with http_session.get(url=authorize_url, allow_redirects=True) as response:
            assert response.status == 200
    async with asyncio.timeout(10.0):
        while _connector_row(screen=screen, connector_id="fake_oauth")[1] != "Connected":
            await pilot.pause(delay=0.01)


@pytest.mark.asyncio
async def test_revoke_status_reports_provider_result_instead_of_operator_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Show provider revocation only after the real service confirms it and removes local state."""
    connectors_dir: Path = tmp_path / "connectors"
    connector_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    async with StubIdentityProvider() as identity_provider:
        monkeypatch.setenv("FAKE_CONNECTOR_IDP_URL", identity_provider.base_url)
        app: SloTUI = SloTUI(session=_build_session(workdir=tmp_path))
        connector_screen: ConnectorConnectScreen = ConnectorConnectScreen(
            service=connector_service,
            connector_id="fake_oauth",
            adapter_reference=_FAKE_OAUTH_ADAPTER_REFERENCE,
            owns_service=True,
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.push_screen(connector_screen)
            await pilot.pause()
            await pilot.press("enter")
            await _complete_fake_oauth(screen=connector_screen, pilot=pilot)

            await pilot.press("x")
            await pilot.pause()
            confirmation_text: str = str(connector_screen.query_one("#connector-status", Static).render())
            assert "Attempt remote revocation of Fake OAuth" in confirmation_text
            assert _connector_row(screen=connector_screen, connector_id="fake_oauth")[1] == "Connected"

            await pilot.press("x")
            async with asyncio.timeout(10.0):
                while (
                    _connector_row(screen=connector_screen, connector_id="fake_oauth")[1] != "Not connected"
                ):
                    await pilot.pause(delay=0.01)
            outcome_text: str = str(connector_screen.query_one("#connector-status", Static).render())
            assert outcome_text == "Fake OAuth: revoked and disconnected"
            async with aiohttp.ClientSession() as http_session:
                async with http_session.get(url=f"{identity_provider.base_url}/stats") as response:
                    provider_stats: dict[str, int] = await response.json()
            assert provider_stats["revocations"] == 1


@pytest.mark.asyncio
async def test_telegram_bot_revoke_prompt_and_outcome_require_manual_botfather_rotation(
    tmp_path: Path,
) -> None:
    """Tell the operator that local removal cannot invalidate the Bot API token."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(
        bot_id=123456789, username="example_slo_bot"
    )
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    telegram_bot_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_bot_adapter,
        http_transport=http_transport,
    )
    app: SloTUI = SloTUI(session=_build_session(workdir=tmp_path))
    connector_screen: ConnectorConnectScreen = ConnectorConnectScreen(
        service=connector_service,
        connector_id="telegram_bot",
        owns_service=True,
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(connector_screen)
        await pilot.pause()
        await pilot.press("enter")
        async with asyncio.timeout(10.0):
            while connector_screen.query_one("#connector-input", Input).placeholder != (
                "Telegram Bot API token from BotFather"
            ):
                await pilot.pause(delay=0.01)
        token_input: Input = connector_screen.query_one("#connector-input", Input)
        assert token_input.password is True
        token_input.value = SYNTHETIC_BOT_TOKEN
        await pilot.press("enter")
        async with asyncio.timeout(10.0):
            while _connector_row(screen=connector_screen, connector_id="telegram_bot")[1] != "Connected":
                await pilot.pause(delay=0.01)

        await pilot.press("x")
        await pilot.pause()
        confirmation_text: str = str(connector_screen.query_one("#connector-status", Static).render())
        assert "cannot revoke" in confirmation_text.lower()
        assert "BotFather" in confirmation_text
        assert _connector_row(screen=connector_screen, connector_id="telegram_bot")[1] == "Connected"

        await pilot.press("x")
        async with asyncio.timeout(10.0):
            while _connector_row(screen=connector_screen, connector_id="telegram_bot")[1] != "Not connected":
                await pilot.pause(delay=0.01)
        outcome_text: str = str(connector_screen.query_one("#connector-status", Static).render())
        assert "disconnected locally" in outcome_text.lower()
        assert "token was not revoked" in outcome_text.lower()
        assert "BotFather" in outcome_text
        assert "SLO_TELEGRAM_BOT_TOKEN" not in outcome_text
        assert synthetic_bot_api.methods == ["getMe"]
        assert SYNTHETIC_BOT_TOKEN not in outcome_text


@pytest.mark.asyncio
async def test_bot_authentication_then_warm_session_read_and_keyboard_disconnect(tmp_path: Path) -> None:
    """Authenticate with masked Pilot input, execute a real session tool and remove its binding."""
    import sqlite3
    from src.connectors.permissions.confirmation import ConfirmationGateHolder
    from src.connectors.tools.factory import ConnectorToolFactory

    connectors_dir: Path = tmp_path / "connectors"
    provider: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789)
    transport: httpx.MockTransport = build_synthetic_bot_http_transport(synthetic_bot_api=provider)
    service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir, registry=ConnectorRegistry(), http_transport=transport
    )
    app: SloTUI = SloTUI(session=_build_session(workdir=tmp_path))
    screen: ConnectorConnectScreen = ConnectorConnectScreen(
        service=service, connector_id="telegram_bot", owns_service=False
    )
    session: SloAgentSession | None = None
    try:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.push_screen(screen)
            await pilot.pause()
            await pilot.press("enter")
            async with asyncio.timeout(10):
                while not screen.query_one("#connector-input", Input).password:
                    await pilot.pause(delay=0.01)
            screen.query_one("#connector-input", Input).value = SYNTHETIC_BOT_TOKEN
            await pilot.press("enter")
            async with asyncio.timeout(10):
                while _connector_row(screen=screen, connector_id="telegram_bot")[1] != "Connected":
                    await pilot.pause(delay=0.01)
            agent: SloAgent = SloAgent(
                llm=FauxChatModel(
                    responses=[
                        AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "telegram_bot_telegram_get_chat",
                                    "args": {"chat_id": 1234},
                                    "id": "warm-read",
                                }
                            ],
                        ),
                        AIMessage(content="Known chat read."),
                    ]
                ),
                cwd=str(tmp_path),
                tools=ConnectorToolFactory.build_active_tools(
                    service=service, gate_holder=ConfirmationGateHolder()
                ),
            )
            session = SloAgentSession(agent=agent, workdir=tmp_path, session_id="bot-warm-disconnect")
            events = [event async for event in session.invoke(text="Read the known chat")]
            assert any(event.kind == "tool_result" for event in events)
            assert provider.methods == ["getMe", "getChat"]
            await pilot.press("d")
            await pilot.pause()
            assert _connector_row(screen=screen, connector_id="telegram_bot")[1] == "Connected"
            await pilot.press("d")
            async with asyncio.timeout(10):
                while _connector_row(screen=screen, connector_id="telegram_bot")[1] != "Not connected":
                    await pilot.pause(delay=0.01)
            assert provider.methods == ["getMe", "getChat"]
            with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
                assert database_connection.execute(
                    "SELECT COUNT(*) FROM provider_credentials"
                ).fetchone() == (0,)
            await pilot.press("escape")
    finally:
        if session is not None:
            await session.close_agent_resources()
        await service.close()


@pytest.mark.asyncio
async def test_mounted_warm_bot_session_opens_connect_and_disconnects(tmp_path: Path) -> None:
    """Reuse the mounted session's tool service through the app's public factory seam."""
    import sqlite3
    from src.connectors.permissions.confirmation import ConfirmationGateHolder
    from src.connectors.tools.factory import ConnectorToolFactory
    from tests.connectors.telegram_bot._bot_service import build_connect_request
    from tests.connectors.telegram_bot.test_bot_adapter import ScriptedBotCallbacks

    connectors_dir: Path = tmp_path / "connectors"
    provider: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789)
    transport: httpx.MockTransport = build_synthetic_bot_http_transport(synthetic_bot_api=provider)
    service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir, registry=ConnectorRegistry(), http_transport=transport
    )
    await service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
    agent: SloAgent = SloAgent(
        llm=FauxChatModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "telegram_bot_telegram_get_chat",
                            "args": {"chat_id": 1234},
                            "id": "mounted-warm-read",
                        }
                    ],
                ),
                AIMessage(content="Known chat read."),
            ]
        ),
        cwd=str(tmp_path),
        tools=ConnectorToolFactory.build_active_tools(service=service, gate_holder=ConfirmationGateHolder()),
    )
    session: SloAgentSession = SloAgentSession(
        agent=agent, workdir=tmp_path, session_id="mounted-bot-session"
    )
    app: SloTUI = SloTUI(session=session, connector_service_factory=lambda: service)
    try:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            events = [event async for event in session.invoke(text="Read the known chat")]
            assert any(event.kind == "tool_result" for event in events)
            assert provider.methods == ["getMe", "getChat"]
            await pilot.press(
                "slash",
                "c",
                "o",
                "n",
                "n",
                "e",
                "c",
                "t",
                "space",
                "t",
                "e",
                "l",
                "e",
                "g",
                "r",
                "a",
                "m",
                "underscore",
                "b",
                "o",
                "t",
                "enter",
            )
            async with asyncio.timeout(10):
                while not isinstance(app.screen, ConnectorConnectScreen):
                    await pilot.pause(delay=0.01)
            screen: ConnectorConnectScreen = app.screen
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            assert _connector_row(screen=screen, connector_id="telegram_bot")[1] == "Connected"
            await pilot.press("d")
            async with asyncio.timeout(10):
                while _connector_row(screen=screen, connector_id="telegram_bot")[1] != "Not connected":
                    await pilot.pause(delay=0.01)
            assert provider.methods == ["getMe", "getChat"]
            with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
                assert database_connection.execute(
                    "SELECT COUNT(*) FROM provider_credentials"
                ).fetchone() == (0,)
            await pilot.press("escape")
    finally:
        await session.close_agent_resources()
        await service.close()
