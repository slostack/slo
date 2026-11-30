"""Gmail manual redirect entry through the real slash route and modal."""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from textual.widgets import Input, Static

from src.auth.browser_host import BrowserHost
from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from src.connectors.adapters.google_auth import GoogleAuthClientConfigDAO, GoogleAuthHelper
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.tui.app import SloTUI
from src.tui.authentication.widgets.authorization_link import AuthorizationLink
from src.tui.connectors.connect_screen import ConnectorConnectScreen
from tests.connectors._fakes import StubIdentityProvider
from tests.connectors.test_gmail_journey import LocalGoogleProviderRegistry
from tests.connectors.test_gmail_lifecycle import build_service
from tests.tui.connectors.test_connect_screen import _build_session
from tests.tui.conftest import _suppress_auth_modal  # noqa: F401 -- reuse established TUI fixture


@pytest.mark.parametrize("terminal_size", [(80, 24), (60, 15)])
async def test_slash_gmail_manual_paste_persists_verified_identity(
    tmp_path: Path, terminal_size: tuple[int, int]
) -> None:
    """Submit a full redirect in the modal without a custom adapter or browser callback."""

    async def userinfo(request: web.Request) -> web.Response:
        """Return verified identity with benign extra OIDC claims."""
        return web.json_response(
            {"sub": "tui-subject", "email": "user@example.com", "email_verified": True, "name": "User"}
        )

    application = web.Application()
    application.router.add_get("/userinfo", userinfo)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=provider.base_url),
            config=GoogleAuthClientConfigDAO(userinfo_url=str(server.make_url("/userinfo"))),
            browser_host=BrowserHost(environment={}, platform="linux"),
        )
        adapter = GmailConnectorAdapter(google_auth=helper)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        service: ConnectorService = build_service(repository=repository, adapter=adapter)
        app = SloTUI(session=_build_session(workdir=tmp_path), connector_service_factory=lambda: service)
        try:
            async with app.run_test(size=terminal_size) as pilot:
                await pilot.pause()
                assert app._input is not None
                app._input.load_text("/connect gmail")
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, ConnectorConnectScreen)
                screen: ConnectorConnectScreen = app.screen
                await pilot.press("enter")
                async with asyncio.timeout(10):
                    while not screen.query_one("#connector-authorize-link", AuthorizationLink).url:
                        await pilot.pause(delay=0.01)
                consent = parse_qs(
                    urlsplit(screen.query_one("#connector-authorize-link", AuthorizationLink).url).query
                )
                assert "include_granted_scopes" not in consent
                redirect: str = (
                    consent["redirect_uri"][0]
                    + "?"
                    + urlencode({"code": "valid-code", "state": consent["state"][0]})
                )
                manual_input: Input = screen.query_one("#connector-input", Input)
                manual_input.value = redirect
                manual_input.focus()
                await pilot.press("enter")
                async with asyncio.timeout(10):
                    while "Gmail: connected" not in str(
                        screen.query_one("#connector-status", Static).render()
                    ):
                        await pilot.pause(delay=0.01)
                connection, credential, bindings = await repository.find_by_provider_full(
                    provider_key="google"
                )
                assert connection is not None and credential is not None
                assert connection.account_subject == "tui-subject"
                assert connection.account_label == "user@example.com"
                assert credential.credential_version == 1
                assert bindings[0].adapter_ref is None
                assert (tmp_path / "connectors" / "connectors.db").stat().st_mode & 0o777 == 0o600
                await pilot.press("escape")
        finally:
            await service.close()
            await adapter.close()
            await helper.close()
