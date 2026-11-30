"""Textual Pilot journeys for the connector list modal and its keyboard lifecycle actions."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from langchain_core.messages import AIMessage
from textual.pilot import Pilot
from textual.widgets import Button, DataTable, Static

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.locks import ConnectorLockManager
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.errors import ConnectorRevokeUnsupportedError
from src.connectors.service import ConnectorService
from src.tui.app import SloTUI
from src.tui.authentication.widgets.authorization_link import AuthorizationLink
from src.tui.connectors.connect_screen import ConnectorConnectScreen
from tests.connectors._fakes import FakeOAuthConnector, StubIdentityProvider

_ADAPTER_REFERENCE: str = "tests.connectors._fakes:FakeOAuthConnector"
_UNSUPPORTED_REVOKE_ADAPTER_REFERENCE: str = (
    "tests.tui.connectors.test_connect_screen:UnsupportedRevokeConnector"
)


class UnsupportedRevokeConnector(FakeOAuthConnector):
    """Use a real OAuth test grant whose adapter explicitly cannot revoke remotely."""

    async def revoke(self, *, context: object) -> None:
        """Report the unsupported provider operation through the connector contract."""
        raise ConnectorRevokeUnsupportedError("remote_revoke_unsupported")


class RecordingConnectorService(ConnectorService):
    """Real connector service that counts how often its owner closes it."""

    def __init__(self, *, connectors_dir: Path) -> None:
        """Build the real repository, locks and refresher under one connectors directory."""
        repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
        lock_manager: ConnectorLockManager = ConnectorLockManager(
            locks_dir=repository.connectors_dir / "locks"
        )
        super().__init__(
            repository=repository,
            registry=ConnectorRegistry(),
            lock_manager=lock_manager,
            refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
        )
        self.close_count: int = 0

    async def close(self) -> None:
        """Count ownership cleanup before closing the real service resources."""
        self.close_count += 1
        await super().close()


def _build_session(*, workdir: Path) -> SloAgentSession:
    """Build the real app session required to exercise slash routing in Pilot."""
    return SloAgentSession(
        agent=SloAgent(
            llm=FauxChatModel(responses=[AIMessage(content="unused")]), cwd=str(workdir), tools=[]
        ),
        workdir=workdir,
        session_id="connector-screen-test",
    )


def _connector_row(*, screen: ConnectorConnectScreen, connector_id: str) -> list[str]:
    """Return the rendered cells of one connector row."""
    connector_table: DataTable[str] = screen.query_one("#connector-list", DataTable)
    return [str(cell) for cell in connector_table.get_row(connector_id)]


def _highlighted_connector_id(*, screen: ConnectorConnectScreen) -> str:
    """Return the connector id under the list cursor."""
    connector_table: DataTable[str] = screen.query_one("#connector-list", DataTable)
    row_key, _column_key = connector_table.coordinate_to_cell_key(connector_table.cursor_coordinate)
    return str(row_key.value)


async def _wait_for_row_status(
    *, screen: ConnectorConnectScreen, pilot: Pilot, connector_id: str, status_label: str
) -> None:
    """Wait until a connector row shows the expected status label."""
    async with asyncio.timeout(10.0):
        while _connector_row(screen=screen, connector_id=connector_id)[1] != status_label:
            await pilot.pause(delay=0.01)


async def _wait_for_authorize_url(*, screen: ConnectorConnectScreen, pilot: Pilot) -> str:
    """Wait for the sign-in panel to publish the provider authorization URL."""
    async with asyncio.timeout(10.0):
        while not screen.query_one("#connector-authorize-link", AuthorizationLink).url:
            await pilot.pause(delay=0.01)
    return screen.query_one("#connector-authorize-link", AuthorizationLink).url


async def _sign_in_through_local_identity_provider(*, screen: ConnectorConnectScreen, pilot: Pilot) -> None:
    """Follow the published authorization link through the stub IdP callback."""
    authorize_url: str = await _wait_for_authorize_url(screen=screen, pilot=pilot)
    async with aiohttp.ClientSession() as http_session:
        async with http_session.get(url=authorize_url, allow_redirects=True) as response:
            assert response.status == 200
    await _wait_for_row_status(
        screen=screen, pilot=pilot, connector_id="fake_oauth", status_label="Connected"
    )


@pytest.mark.parametrize("terminal_size", [(80, 24), (60, 15)])
@pytest.mark.asyncio
async def test_connector_modal_lists_builtin_connectors_without_buttons_or_database(
    tmp_path: Path, terminal_size: tuple[int, int]
) -> None:
    """List every built-in connector with its state, preselect the target and create no database."""
    connectors_dir: Path = tmp_path / "connectors"
    app: SloTUI = SloTUI(session=_build_session(workdir=tmp_path))
    screen: ConnectorConnectScreen = ConnectorConnectScreen(
        service=ConnectorService.build(connectors_dir=connectors_dir),
        connector_id="google_drive_docs",
        owns_service=True,
    )
    async with app.run_test(size=terminal_size) as pilot:
        await pilot.pause()
        app.push_screen(screen)
        await pilot.pause()

        assert _connector_row(screen=screen, connector_id="gmail") == ["Gmail", "Not connected", ""]
        assert _connector_row(screen=screen, connector_id="google_drive_docs")[:2] == [
            "Google Drive & Docs",
            "Not connected",
        ]
        assert _connector_row(screen=screen, connector_id="whatsapp_experimental")[1] == "Unavailable"
        assert _highlighted_connector_id(screen=screen) == "google_drive_docs"
        assert not screen.query(Button)
        assert screen.query_one("#connector-auth-panel").display is False
        hints: Static = screen.query_one("#connector-hints", Static)
        assert "enter connect" in str(hints.render())
        assert hints.region.y + hints.region.height <= terminal_size[1]
        assert not (connectors_dir / "connectors.db").exists()

        await pilot.press("down", "down")
        await pilot.pause()
        assert _highlighted_connector_id(screen=screen) == "whatsapp_experimental"
        await pilot.press("enter")
        await pilot.pause()
        assert "not available" in str(screen.query_one("#connector-status", Static).render())
        await pilot.press("escape")
        await pilot.pause()


@pytest.mark.asyncio
async def test_telegram_tdlib_is_retired_for_new_connect_without_creating_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explain TDLib retirement without prompting for native credentials or creating SQLite state."""
    for environment_key in (
        "SLO_TELEGRAM_TDLIB_API_ID",
        "SLO_TELEGRAM_TDLIB_API_HASH",
        "SLO_TELEGRAM_APP_ID",
        "SLO_TELEGRAM_API_HASH",
    ):
        monkeypatch.delenv(environment_key, raising=False)

    connectors_dir: Path = tmp_path / "connectors"
    app: SloTUI = SloTUI(session=_build_session(workdir=tmp_path))
    screen: ConnectorConnectScreen = ConnectorConnectScreen(
        service=ConnectorService.build(connectors_dir=connectors_dir),
        connector_id="telegram_tdlib",
        owns_service=True,
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(screen)
        await pilot.pause()

        assert _connector_row(screen=screen, connector_id="telegram_tdlib") == [
            "Telegram",
            "Not connected",
            "",
        ]
        assert _highlighted_connector_id(screen=screen) == "telegram_tdlib"
        assert not (connectors_dir / "connectors.db").exists()
        await pilot.press("enter")
        await pilot.pause()
        status_text: str = str(screen.query_one("#connector-status", Static).render())
        assert "retired" in status_text.lower()
        assert "Telegram Bot" in status_text
        assert "SLO_TELEGRAM_TDLIB_API_ID" not in status_text
        assert not (connectors_dir / "connectors.db").exists()
        await pilot.press("escape")
        await pilot.pause()


@pytest.mark.asyncio
async def test_connector_modal_keyboard_lifecycle_connect_refresh_disconnect_revoke_and_cancel(
    tmp_path: Path,
) -> None:
    """Drive connect, refresh, confirmed disconnect, confirmed revoke and cancelled sign-in by keys."""
    connectors_dir: Path = tmp_path / "connectors"
    owned_service: RecordingConnectorService = RecordingConnectorService(connectors_dir=connectors_dir)
    database_path: Path = connectors_dir / "connectors.db"
    async with StubIdentityProvider() as identity_provider:
        app: SloTUI = SloTUI(session=_build_session(workdir=tmp_path))
        screen: ConnectorConnectScreen = ConnectorConnectScreen(
            service=owned_service,
            connector_id="fake_oauth",
            adapter_reference=_ADAPTER_REFERENCE,
            owns_service=True,
        )
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("FAKE_CONNECTOR_IDP_URL", identity_provider.base_url)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                app.push_screen(screen)
                await pilot.pause()
                assert _highlighted_connector_id(screen=screen) == "fake_oauth"

                await pilot.press("enter")
                await pilot.pause()
                assert screen.query_one("#connector-auth-panel").display is True
                await _sign_in_through_local_identity_provider(screen=screen, pilot=pilot)
                assert screen.query_one("#connector-auth-panel").display is False
                assert "r refresh" in str(screen.query_one("#connector-hints", Static).render())

                await pilot.press("r")
                await pilot.pause()
                with sqlite3.connect(database_path) as database_connection:
                    assert database_connection.execute(
                        "SELECT credential_version FROM provider_connections"
                    ).fetchone() == (2,)

                await pilot.press("d")
                await pilot.pause()
                assert "press d again" in str(screen.query_one("#connector-status", Static).render())
                with sqlite3.connect(database_path) as database_connection:
                    assert database_connection.execute("SELECT 1 FROM connector_bindings").fetchone() == (1,)
                await pilot.press("d")
                await _wait_for_row_status(
                    screen=screen, pilot=pilot, connector_id="fake_oauth", status_label="Not connected"
                )
                with sqlite3.connect(database_path) as database_connection:
                    assert database_connection.execute("SELECT 1 FROM connector_bindings").fetchone() is None

                await pilot.press("enter")
                await _sign_in_through_local_identity_provider(screen=screen, pilot=pilot)
                await pilot.press("x", "x")
                await _wait_for_row_status(
                    screen=screen, pilot=pilot, connector_id="fake_oauth", status_label="Not connected"
                )
                with sqlite3.connect(database_path) as database_connection:
                    assert (
                        database_connection.execute("SELECT 1 FROM provider_connections").fetchone() is None
                    )

                await pilot.press("enter")
                authorize_url: str = await _wait_for_authorize_url(screen=screen, pilot=pilot)
                redirect_uri: str = parse_qs(urlsplit(authorize_url).query)["redirect_uri"][0]
                callback_port: int = urlsplit(redirect_uri).port or 0
                await pilot.press("escape")
                await pilot.pause()
                assert screen.query_one("#connector-auth-panel").display is False
                with pytest.raises(OSError):
                    await asyncio.open_connection(host="127.0.0.1", port=callback_port)
                await pilot.press("escape")
                await pilot.pause()
    assert owned_service.close_count == 1


@pytest.mark.asyncio
async def test_revoke_confirmation_and_result_are_truthful_when_remote_revoke_is_unsupported(
    tmp_path: Path,
) -> None:
    """Explain manual BotFather rotation rather than claiming unsupported revocation succeeded."""
    connectors_dir: Path = tmp_path / "connectors"
    service: RecordingConnectorService = RecordingConnectorService(connectors_dir=connectors_dir)
    app: SloTUI = SloTUI(session=_build_session(workdir=tmp_path))

    async with StubIdentityProvider() as identity_provider:
        screen: ConnectorConnectScreen = ConnectorConnectScreen(
            service=service,
            connector_id="fake_oauth",
            adapter_reference=_UNSUPPORTED_REVOKE_ADAPTER_REFERENCE,
            owns_service=True,
        )
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("FAKE_CONNECTOR_IDP_URL", identity_provider.base_url)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                app.push_screen(screen)
                await pilot.pause()

                await pilot.press("enter")
                await _sign_in_through_local_identity_provider(screen=screen, pilot=pilot)
                await pilot.press("x")
                await pilot.pause()
                confirmation_text: str = str(screen.query_one("#connector-status", Static).render())
                assert "Attempt remote revocation of Fake OAuth" in confirmation_text
                assert "BotFather" not in confirmation_text
                await pilot.press("x")
                await _wait_for_row_status(
                    screen=screen, pilot=pilot, connector_id="fake_oauth", status_label="Not connected"
                )
                outcome_text: str = str(screen.query_one("#connector-status", Static).render())
                assert "remote revocation was not completed" in outcome_text.lower()
                assert "BotFather" not in outcome_text

    assert identity_provider is not None
    assert service.close_count == 1


@pytest.mark.asyncio
async def test_slash_connect_opens_owned_list_and_borrowed_service_stays_open(tmp_path: Path) -> None:
    """Route /connect <id> to a preselected list, close owned services and leave borrowed ones open."""
    from src.tui.slash_router import SlashRouter

    connect_command = SlashRouter.registry().resolve(token="connect")
    assert connect_command is not None
    assert connect_command.usage == "/connect [connector_id]"
    factory_calls: list[RecordingConnectorService] = []

    def build_owned_service() -> ConnectorService:
        """Build and retain the exact service instance transferred to the modal."""
        owned_service: RecordingConnectorService = RecordingConnectorService(
            connectors_dir=tmp_path / "owned"
        )
        factory_calls.append(owned_service)
        return owned_service

    app: SloTUI = SloTUI(
        session=_build_session(workdir=tmp_path), connector_service_factory=build_owned_service
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app._input is not None
        app._input.load_text("/connect gmail")
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ConnectorConnectScreen)
        assert _highlighted_connector_id(screen=app.screen) == "gmail"
        await pilot.press("escape")
        await pilot.pause()
    assert len(factory_calls) == 1
    assert factory_calls[0].close_count == 1

    borrowed_service: RecordingConnectorService = RecordingConnectorService(
        connectors_dir=tmp_path / "borrowed"
    )
    borrowed_app: SloTUI = SloTUI(session=_build_session(workdir=tmp_path))
    async with borrowed_app.run_test(size=(60, 15)) as borrowed_pilot:
        await borrowed_pilot.pause()
        borrowed_app.push_screen(ConnectorConnectScreen(service=borrowed_service, owns_service=False))
        await borrowed_pilot.pause()
        await borrowed_pilot.press("escape")
        await borrowed_pilot.pause()
    assert borrowed_service.close_count == 0
    await borrowed_service.close()


@pytest.mark.asyncio
async def test_slash_connect_borrows_the_chat_session_connector_service(tmp_path: Path) -> None:
    """WHEN /connect opens after agent construction, THEN its modal borrows the session's service."""
    session: SloAgentSession = SloAgentSession.build(
        config=SessionConfigDAO(
            workdir=tmp_path,
            model_name="gpt-5.4",
            history_root=tmp_path / "history",
        )
    )
    _agent = session.agent
    session_connector_service = session.get_connector_service()
    assert session_connector_service is not None
    factory_calls: list[ConnectorService] = []

    def build_owned_service() -> ConnectorService:
        """Record an owned-service fallback that should not be needed for this session."""
        owned_service: ConnectorService = ConnectorService.build(connectors_dir=tmp_path / "owned")
        factory_calls.append(owned_service)
        return owned_service

    app: SloTUI = SloTUI(session=session, connector_service_factory=build_owned_service)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app._input is not None
        app._input.load_text("/connect telegram_tdlib")
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ConnectorConnectScreen)
        assert app.screen._service is session_connector_service
        assert app.screen._owns_service is False
        await pilot.press("escape")
        await pilot.pause()
    assert factory_calls == []
    assert await session_connector_service.status(connector_id="telegram_tdlib")
    await session.close_agent_resources()


@pytest.mark.asyncio
async def test_slash_connect_admits_before_session_preparation() -> None:
    """Dispatch /connect directly while model/session preparation is unavailable."""
    from src.tui.slash_router import SlashRouter

    admission = SlashRouter.admit(line="/connect fake_oauth", preparation_status="failed")
    assert admission.action == "dispatch"
