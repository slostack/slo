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


@pytest.mark.parametrize(
    "operation,revoke_status", [("disconnect", 200), ("revoke", 200), ("revoke", 400), ("revoke", 503)]
)
async def test_cli_gmail_shared_disconnect_and_fresh_revoke(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    revoke_status: int,
) -> None:
    """Drive production CLI teardown from independently seeded shared Google SQLite state."""
    connectors_dir: Path = tmp_path / "connectors"
    assert connectors_dir.resolve().is_relative_to(tmp_path.resolve())
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_ID", "local-cli-client")
    context = build_google_context()
    repository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    await repository.open()
    try:
        await repository.commit_connection_atomic(
            connection=context.connection,
            credential=context.credential,
            binding=context.binding,
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        await repository.upsert_binding_only(
            binding=context.binding.model_copy(update={"connector_id": "google_drive_docs"}),
            expected_connection_security_version=context.connection.security_version,
        )
    finally:
        await repository.close()
    revocations: list[str] = []

    async def revoke(request: web.Request) -> web.Response:
        """Record the one allowed remote revoke without contacting Google."""
        revocations.append(str((await request.post())["token"]))
        return web.json_response({"error": "invalid_token"}, status=revoke_status)

    application = web.Application()
    application.router.add_post("/revoke", revoke)
    async with TestServer(application) as server:
        original_post = httpx.AsyncClient.post

        async def local_revoke(self: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
            """Redirect only the vendor revoke endpoint and reject unexpected traffic."""
            assert url == "https://oauth2.googleapis.com/revoke"
            return await original_post(self, url=str(server.make_url("/revoke")), **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "post", local_revoke)
        runner = CliRunner()
        result = await asyncio.wait_for(
            asyncio.to_thread(runner.invoke, app, ["connector", operation, "gmail"]),
            timeout=30,
        )
        if operation == "revoke":
            assert result.exit_code == 4, result.output
            assert revocations == []
            with sqlite3.connect(repository.db_path) as database:
                assert database.execute("SELECT security_version FROM provider_connections").fetchone() == (
                    1,
                )
                assert database.execute("SELECT count(*) FROM connector_bindings").fetchone() == (2,)
                assert database.execute("SELECT refresh_token FROM provider_credentials").fetchone() == (
                    "old-refresh-token",
                )
            result = await asyncio.wait_for(
                asyncio.to_thread(runner.invoke, app, ["connector", "revoke", "gmail", "--revoke-shared"]),
                timeout=30,
            )
        assert result.exit_code == 0, result.output
        assert "old-refresh-token" not in result.output
        with sqlite3.connect(repository.db_path) as database:
            if operation == "disconnect":
                assert revocations == []
                assert database.execute("SELECT connector_id FROM connector_bindings").fetchall() == [
                    ("google_drive_docs",)
                ]
                assert database.execute("SELECT security_version FROM provider_connections").fetchone() == (
                    2,
                )
                assert database.execute("SELECT refresh_token FROM provider_credentials").fetchone() == (
                    "old-refresh-token",
                )
            else:
                assert revocations == ["old-refresh-token"]
                for table in ("provider_connections", "provider_credentials", "connector_bindings"):
                    assert database.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
                if revoke_status == 503:
                    assert "revoke_failed" in result.output


async def test_cli_connect_gmail_without_adapter_persists_verified_identity(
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
            asyncio.to_thread(CliRunner().invoke, app, ["connect", "gmail"]), timeout=30
        )
        assert result.exit_code == 0, result.output
        assert "gmail\tconnected\tcli@example.com" in result.output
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
            ).fetchone() == ("gmail", None)
            assert database.execute(
                "SELECT access_token, refresh_token FROM provider_credentials"
            ).fetchone() == ("stub-access-token-0001", "stub-refresh-token-0001")
