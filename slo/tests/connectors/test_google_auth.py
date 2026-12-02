"""Shared Google authentication against controlled local HTTP, never live Google."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.connectors.adapters.google_auth import GoogleAuthClientConfigDAO, GoogleAuthHelper
from src.connectors.dao import (
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
)
from src.connectors.errors import ConnectorAuthError, ConnectorReauthRequiredError, ConnectorTransportError


def build_google_context() -> ConnectorExecutionContextDAO:
    """Build a coherent committed Google credential for HTTP boundary tests."""
    connection_id: str = str(uuid4())
    now: datetime = datetime.now(timezone.utc)
    return ConnectorExecutionContextDAO(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="google",
            account_label="user@example.com",
            account_subject="google-subject",
            auth_method=ConnectorAuthMethod.OAUTH_PKCE,
            status=ConnectorStatus.CONNECTED,
            created_at=now,
            updated_at=now,
        ),
        binding=ConnectorBindingDAO(
            connector_id="gmail",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            created_at=now,
            updated_at=now,
        ),
        credential=ProviderCredentialDAO(access_token="old-access-token", refresh_token="old-refresh-token"),
    )


@pytest.fixture
async def google_server() -> AsyncIterator[TestServer]:
    """Serve bounded local Google responses; each test supplies its own HTTP handler."""
    application: web.Application = web.Application()
    server: TestServer = TestServer(application)
    yield server
    await server.close()


@pytest.mark.parametrize("verified", [False, 1, "true", "yes", None])
async def test_google_userinfo_rejects_non_verified_identity(
    google_server: TestServer,
    verified: object,
) -> None:
    """Reject non-boolean or false verification without echoing provider identity."""

    async def userinfo(request: web.Request) -> web.Response:
        """Return the controlled identity response."""
        return web.json_response({"sub": "subject", "email": "user@example.com", "email_verified": verified})

    google_server.app.router.add_get("/userinfo", userinfo)
    await google_server.start_server()
    async with httpx.AsyncClient() as borrowed_client:
        helper: GoogleAuthHelper = GoogleAuthHelper(
            http_client=borrowed_client,
            config=GoogleAuthClientConfigDAO(userinfo_url=str(google_server.make_url("/userinfo"))),
        )
        try:
            with pytest.raises(ConnectorAuthError, match="unverified_google_email"):
                await helper.fetch_userinfo(access_token="synthetic-access-token")
        finally:
            await helper.close()
        assert not borrowed_client.is_closed


async def test_google_auth_helper_refresh_revoke_and_client_close(
    google_server: TestServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve omitted grants/tokens, clear explicit grants and revoke idempotently without retries."""
    monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_ID", "synthetic-desktop-client")
    responses: list[tuple[int, object]] = [
        (200, {"access_token": "fresh-access-token", "expires_in": 60}),
        (200, {"access_token": "fresh-access-token", "scope": " "}),
        (200, {"access_token": "fresh-access-token", "scope": "b a b"}),
        (400, {"error": "invalid_grant", "description": "old-refresh-token"}),
        (503, {"error": "old-refresh-token"}),
        (200, {"access_token": "short"}),
        (200, {"access_token": "fresh-access-token", "expires_in": 10**100}),
    ]
    forms: list[dict[str, str]] = []

    async def token(request: web.Request) -> web.Response:
        """Record the form and return the next scripted Google response."""
        forms.append({key: str(value) for key, value in (await request.post()).items()})
        status, payload = responses.pop(0)
        return web.json_response(payload, status=status)

    async def revoke(request: web.Request) -> web.Response:
        """Treat an already-revoked token as idempotent success."""
        assert (await request.post())["token"] == "old-refresh-token"
        return web.json_response({"error": "invalid_token"}, status=400)

    google_server.app.router.add_post("/token", token)
    google_server.app.router.add_post("/revoke", revoke)
    await google_server.start_server()
    helper: GoogleAuthHelper = GoogleAuthHelper(
        config=GoogleAuthClientConfigDAO(
            token_url_override=str(google_server.make_url("/token")),
            revoke_url_override=str(google_server.make_url("/revoke")),
        )
    )
    context: ConnectorExecutionContextDAO = build_google_context()
    try:
        refreshed = await helper.refresh(context=context)
        assert refreshed.credential.credential_version == 2
        assert refreshed.credential.refresh_token == "old-refresh-token"
        assert refreshed.granted_scopes is None
        assert refreshed.expires_at is not None
        assert (await helper.refresh(context=context)).granted_scopes == ()
        assert (await helper.refresh(context=context)).granted_scopes == ("a", "b")
        for error_type in (
            ConnectorReauthRequiredError,
            ConnectorTransportError,
            ConnectorAuthError,
            ConnectorAuthError,
        ):
            with pytest.raises(error_type) as caught:
                await helper.refresh(context=context)
            assert "old-refresh-token" not in str(caught.value)
        await helper.revoke(context=context)
    finally:
        await helper.close()
        await helper.close()
    assert len(forms) == 7
    assert all("client_secret" not in form for form in forms)
    assert all(form["grant_type"] == "refresh_token" for form in forms)


async def test_google_userinfo_accepts_extra_claims_with_borrowed_httpx_client(
    google_server: TestServer,
) -> None:
    """Project only verified identity claims and leave the borrowed client usable."""

    async def userinfo(request: web.Request) -> web.Response:
        """Return benign extra OIDC claims along with a verified identity."""
        assert request.headers["Authorization"] == "Bearer synthetic-access-token"
        return web.json_response(
            {"sub": "subject", "email": "user@example.com", "email_verified": True, "name": "User"}
        )

    google_server.app.router.add_get("/userinfo", userinfo)
    await google_server.start_server()
    async with httpx.AsyncClient() as borrowed_client:
        helper: GoogleAuthHelper = GoogleAuthHelper(
            http_client=borrowed_client,
            config=GoogleAuthClientConfigDAO(userinfo_url=str(google_server.make_url("/userinfo"))),
        )
        try:
            identity = await helper.fetch_userinfo(access_token="synthetic-access-token")
            assert identity.sub == "subject"
            assert identity.email == "user@example.com"
        finally:
            await helper.close()
        assert not borrowed_client.is_closed
