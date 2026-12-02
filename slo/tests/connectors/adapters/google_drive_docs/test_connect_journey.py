"""Actual Typer connect journey with Google HTTP redirected to local aiohttp servers."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import aiohttp
import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from typer.testing import CliRunner

from src.cli.app import app
from tests.connectors._fakes import StubIdentityProvider
from src.connectors.repository import ConnectorMetadataRepository
from tests.connectors.test_google_auth import build_google_context


async def test_cli_and_tui_connect_google_drive_docs_uses_full_scopes_without_incremental_param(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the actual CLI parser and production factory through OAuth into real SQLite.

    Only third-party HTTP/browser boundaries are redirected. No service, repository,
    registry, helper or CLI method is replaced.
    """
    import webbrowser

    connectors_dir: Path = tmp_path / "connectors"
    assert connectors_dir.resolve().is_relative_to(tmp_path.resolve())
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_ID", "local-cli-client")
    monkeypatch.setenv("DISPLAY", ":test")
    calls: list[str] = []

    async def userinfo(request: web.Request) -> web.Response:
        """Return the verified Google identity at the external boundary."""
        calls.append(request.path)
        return web.json_response(
            {"sub": "cli-google-sub", "email": "cli@example.com", "email_verified": True, "name": "CLI User"}
        )

    application = web.Application()
    application.router.add_get("/userinfo", userinfo)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        original_post = aiohttp.ClientSession.post
        original_get = httpx.AsyncClient.get
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

        def local_token_post(self: aiohttp.ClientSession, url: str, **kwargs: Any) -> Any:
            """Redirect only Google's token HTTP request to the local provider."""
            assert url == "https://oauth2.googleapis.com/token"
            return original_post(self, url=f"{provider.base_url}/token", **kwargs)

        async def local_userinfo_get(self: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
            """Redirect only Google's OIDC HTTP request; reject unexpected traffic."""
            assert url == "https://openidconnect.googleapis.com/v1/userinfo"
            return await original_get(self, url=str(server.make_url("/userinfo")), **kwargs)

        async def follow_consent(*, url: str) -> None:
            """Follow the authorization request into the real dynamic loopback listener."""
            from urllib.parse import parse_qs, urlsplit

            consent = parse_qs(urlsplit(url).query)
            assert "include_granted_scopes" not in consent
            assert set(consent["scope"][0].split()) == {
                "https://www.googleapis.com/auth/drive",
                "https://www.googleapis.com/auth/documents",
                "openid",
                "https://www.googleapis.com/auth/userinfo.email",
            }
            local_url: str = url.replace(
                "https://accounts.google.com/o/oauth2/v2/auth", f"{provider.base_url}/authorize"
            )
            async with aiohttp.ClientSession() as session:
                async with session.get(url=local_url, allow_redirects=True) as response:
                    assert response.status == 200

        def open_local_browser(url: str) -> bool:
            """Drive the browser boundary without launching any host browser."""
            asyncio.run_coroutine_threadsafe(follow_consent(url=url), loop).result(timeout=20)
            return True

        monkeypatch.setattr(aiohttp.ClientSession, "post", local_token_post)
        monkeypatch.setattr(httpx.AsyncClient, "get", local_userinfo_get)
        monkeypatch.setattr(webbrowser, "open", open_local_browser)
        result = await asyncio.wait_for(
            asyncio.to_thread(CliRunner().invoke, app, ["connect", "google_drive_docs"]), timeout=30
        )
        assert result.exit_code == 0, result.output
        assert "google_drive_docs\tconnected\tcli@example.com" in result.output
        assert "stub-access-token" not in result.output
        assert "stub-refresh-token" not in result.output
        assert calls == ["/userinfo"]
        database_path: Path = connectors_dir / "connectors.db"
        assert database_path.stat().st_mode & 0o777 == 0o600
        with sqlite3.connect(database_path) as database:
            assert database.execute(
                "SELECT account_subject, account_label, credential_version FROM provider_connections"
            ).fetchone() == ("cli-google-sub", "cli@example.com", 1)
            assert database.execute(
                "SELECT connector_id, adapter_ref FROM connector_bindings"
            ).fetchone() == ("google_drive_docs", None)
            assert database.execute(
                "SELECT access_token, refresh_token FROM provider_credentials"
            ).fetchone() == ("stub-access-token-0001", "stub-refresh-token-0001")


import asyncio
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from textual.widgets import Input, Static

from src.auth.browser_host import BrowserHost
from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
from src.connectors.adapters.google_auth import GoogleAuthClientConfigDAO, GoogleAuthHelper
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.tui.app import SloTUI
from src.tui.authentication.widgets.authorization_link import AuthorizationLink
from src.tui.connectors.connect_screen import ConnectorConnectScreen
from tests.connectors._fakes import StubIdentityProvider
from tests.connectors.test_gmail_journey import LocalGoogleProviderRegistry
from tests.connectors.adapters.google_drive_docs._stub_google import build_service
from tests.tui.connectors.test_connect_screen import _build_session
from tests.tui.conftest import _suppress_auth_modal  # noqa: F401 -- reuse established TUI fixture


@pytest.mark.parametrize("terminal_size", [(80, 24), (60, 15)])
async def test_slash_drive_manual_paste_persists_verified_identity(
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
        adapter = GoogleDriveDocsConnectorAdapter(google_auth_helper=helper)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        service: ConnectorService = build_service(repository=repository, adapter=adapter)
        app = SloTUI(session=_build_session(workdir=tmp_path), connector_service_factory=lambda: service)
        try:
            async with app.run_test(size=terminal_size) as pilot:
                await pilot.pause()
                assert app._input is not None
                app._input.load_text("/connect google_drive_docs")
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
                assert set(consent["scope"][0].split()) == {
                    "https://www.googleapis.com/auth/drive",
                    "https://www.googleapis.com/auth/documents",
                    "openid",
                    "https://www.googleapis.com/auth/userinfo.email",
                }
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
                    while "Google Drive & Docs: connected" not in str(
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


async def test_shared_google_union_reconsent_granular_decline_sub_identity_and_revoke(tmp_path: Path) -> None:
    """A seeded Gmail account survives Drive consent, omission, identity rejection and disconnect."""
    from src.connectors.dao import ConnectRequestDAO
    from src.connectors.errors import ConnectorAuthError, ConnectorSharedAccountError
    from tests.connectors.test_gmail_lifecycle import RecordingGoogleCallbacks
    from tests.connectors.test_google_auth import build_google_context
    from src.connectors.adapters.google_drive_docs.dao import SCOPE_DRIVE_READONLY, SCOPE_DRIVE_FILE

    identity: dict[str, object] = {
        "sub": "google-subject",
        "email": "updated@example.com",
        "email_verified": True,
    }
    tokens: dict[str, object] = {
        "access_token": "drive-new-token",
        "expires_in": 3600,
        "scope": SCOPE_DRIVE_READONLY,
    }
    revocations: list[str] = []

    async def userinfo(request: web.Request) -> web.Response:
        """Serve the mutable test identity."""
        return web.json_response(identity)

    async def token(request: web.Request) -> web.Response:
        """Return actual reduced scopes and omit refresh token."""
        return web.json_response(tokens)

    async def revoke(request: web.Request) -> web.Response:
        """Already-invalid tokens are idempotently revoked."""
        revocations.append(str((await request.post())["token"]))
        return web.json_response({"error": "invalid_token"}, status=400)

    application = web.Application()
    application.router.add_get("/userinfo", userinfo)
    application.router.add_post("/token", token)
    application.router.add_post("/revoke", revoke)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=provider.base_url),
            config=GoogleAuthClientConfigDAO(
                userinfo_url=str(server.make_url("/userinfo")),
                token_url_override=str(server.make_url("/token")),
                revoke_url_override=str(server.make_url("/revoke")),
            ),
            browser_host=BrowserHost(environment={}, platform="linux"),
        )
        adapter = GoogleDriveDocsConnectorAdapter(google_auth_helper=helper)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        await repository.open()
        seeded = build_google_context()
        gmail_scope = "https://www.googleapis.com/auth/gmail.readonly"
        seeded_connection = seeded.connection.model_copy(update={"granted_scopes": (gmail_scope,)})
        await repository.commit_connection_atomic(
            connection=seeded_connection,
            credential=seeded.credential,
            binding=seeded.binding,
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        service = build_service(repository=repository, adapter=adapter)
        callbacks = RecordingGoogleCallbacks()
        try:
            tokens["scope"] = " ".join(
                (
                    gmail_scope,
                    "https://www.googleapis.com/auth/drive",
                    "https://www.googleapis.com/auth/documents",
                    "openid",
                    "https://www.googleapis.com/auth/userinfo.email",
                )
            )
            await service.connect(
                request=ConnectRequestDAO(connector_id="google_drive_docs"), callbacks=callbacks
            )
            connected, credential, bindings = await repository.find_by_provider_full(provider_key="google")
            assert connected is not None and credential is not None
            assert connected.connection_id == seeded.connection.connection_id
            assert (
                connected.account_label == "updated@example.com" and gmail_scope in connected.granted_scopes
            )
            assert credential.refresh_token == "old-refresh-token"
            assert {binding.connector_id for binding in bindings} == {"gmail", "google_drive_docs"}
            assert set(callbacks.consents[-1]["scope"][0].split()) == {
                gmail_scope,
                "https://www.googleapis.com/auth/drive",
                "https://www.googleapis.com/auth/documents",
                "openid",
                "https://www.googleapis.com/auth/userinfo.email",
            }
            snapshot = await repository.find_by_provider_full(provider_key="google")
            identity["sub"] = "different-subject"
            with pytest.raises(ConnectorAuthError, match="account_identity_mismatch"):
                await service.connect(
                    request=ConnectRequestDAO(connector_id="google_drive_docs", force_reauth=True),
                    callbacks=callbacks,
                )
            assert await repository.find_by_provider_full(provider_key="google") == snapshot
            identity["sub"] = "google-subject"
            tokens["scope"] = SCOPE_DRIVE_READONLY
            await service.connect(
                request=ConnectRequestDAO(connector_id="google_drive_docs", force_reauth=True),
                callbacks=callbacks,
            )
            declined, declined_credential, declined_bindings = await repository.find_by_provider_full(
                provider_key="google"
            )
            assert declined is not None and declined_credential is not None
            assert declined.granted_scopes == (SCOPE_DRIVE_READONLY,)
            assert declined.security_version == connected.security_version + 1
            assert declined_credential.credential_version == credential.credential_version + 1
            assert declined_credential.refresh_token == credential.refresh_token
            assert (
                next(binding for binding in declined_bindings if binding.connector_id == "gmail")
                == seeded.binding
            )
            assert gmail_scope in callbacks.consents[-1]["scope"][0].split()
            tokens["scope"] = SCOPE_DRIVE_FILE
            await service.refresh(connector_id="google_drive_docs")
            refreshed, refreshed_credential, _ = await repository.find_by_provider_full(provider_key="google")
            assert refreshed is not None and refreshed_credential is not None
            assert refreshed.security_version > connected.security_version
            assert refreshed_credential.refresh_token == credential.refresh_token
            with pytest.raises(ConnectorSharedAccountError):
                await service.disconnect(connector_id="google_drive_docs", revoke_remote=True)
            assert not revocations
            await service.disconnect(connector_id="google_drive_docs")
            _, _, remaining = await repository.find_by_provider_full(provider_key="google")
            assert [binding.connector_id for binding in remaining] == ["gmail"]
            await service.connect(
                request=ConnectRequestDAO(
                    connector_id="google_drive_docs", requested_scopes=(SCOPE_DRIVE_FILE,)
                ),
                callbacks=callbacks,
            )
            await service.disconnect(
                connector_id="google_drive_docs", revoke_remote=True, revoke_shared_account=True
            )
            assert revocations == ["old-refresh-token"]
            assert await repository.find_by_provider_full(provider_key="google") == (None, None, ())
        finally:
            await service.close()
            await adapter.close()
            await helper.close()
