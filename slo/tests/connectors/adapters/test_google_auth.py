"""Shared GoogleAuthHelper behaviour against a local loopback Google stub."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import uuid4

import aiohttp
import pytest

from src.auth.browser_host import BrowserHost
from src.connectors.adapters.google_auth import (
    GOOGLE_SCOPE_OPENID,
    GOOGLE_SCOPE_USERINFO_EMAIL,
    GoogleAuthClientConfigDAO,
    GoogleAuthHelper,
)
from src.connectors.dao import (
    AdapterAuthRequestDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorTransportError,
)
from tests.connectors.adapters._google_stub import (
    LoopbackRedirectCallbacks,
    StubGoogleResponseDAO,
    StubGoogleServer,
    google_token_response,
    google_userinfo_response,
)

_READONLY: str = "https://www.googleapis.com/auth/gmail.readonly"
_SEND: str = "https://www.googleapis.com/auth/gmail.send"


def build_stub_google_auth_helper(
    *, stub: StubGoogleServer, http_client: Optional[aiohttp.ClientSession] = None
) -> GoogleAuthHelper:
    """Build a helper whose token, revoke and userinfo endpoints point at the stub."""
    return GoogleAuthHelper(
        config=GoogleAuthClientConfigDAO(
            userinfo_url=f"{stub.base_url}/v1/userinfo",
            token_url_override=f"{stub.base_url}/token",
            revoke_url_override=f"{stub.base_url}/revoke",
            timeout_seconds=2.0,
        ),
        http_client=http_client,
        browser_host=BrowserHost(environment={}, platform="linux"),
    )


def _build_context(*, credential: ProviderCredentialDAO) -> ConnectorExecutionContextDAO:
    """Build one committed Google connection context for refresh/revoke."""
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    return ConnectorExecutionContextDAO(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="google",
            account_label="owner@example.com",
            account_subject="google-sub-0001",
            auth_method=ConnectorAuthMethod.OAUTH_PKCE,
            status=ConnectorStatus.CONNECTED,
            granted_scopes=(_READONLY,),
            credential_version=credential.credential_version,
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
        credential=credential,
    )


def _auth_request(*, expected_account_label: Optional[str] = None) -> AdapterAuthRequestDAO:
    """Build a Gmail upgrade request for the send scope."""
    return AdapterAuthRequestDAO(
        connector_id="gmail",
        provider_key="google",
        target_connection_id=str(uuid4()),
        auth_method=ConnectorAuthMethod.OAUTH_PKCE,
        requested_scopes=(_SEND, _READONLY),
        expected_account_label=expected_account_label,
    )


async def test_google_auth_helper_authenticate_union_scopes_and_strict_userinfo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Union re-consent never sends include_granted_scopes and requires a verified OIDC sub."""
    monkeypatch.delenv("SLO_GOOGLE_OAUTH_CLIENT_ID", raising=False)
    async with StubGoogleServer() as stub:
        helper: GoogleAuthHelper = build_stub_google_auth_helper(stub=stub)
        with pytest.raises(ConnectorConfigError, match="oauth_client_id_missing"):
            await helper.authenticate(request=_auth_request(), callbacks=LoopbackRedirectCallbacks())
        assert stub.requests == []

        monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_ID", "stub-client-id.apps.googleusercontent.com")
        stub.script(
            route="POST /token",
            responses=[google_token_response(scope=f"openid {GOOGLE_SCOPE_USERINFO_EMAIL} {_READONLY}")],
        )
        stub.script(route="GET /v1/userinfo", responses=[google_userinfo_response()])
        callbacks: LoopbackRedirectCallbacks = LoopbackRedirectCallbacks()
        auth_result = await helper.authenticate(
            request=_auth_request(expected_account_label="owner@example.com"), callbacks=callbacks
        )
        authorize_query: dict[str, list[str]] = callbacks.authorize_query()
        assert authorize_query["scope"] == [
            " ".join(sorted({GOOGLE_SCOPE_OPENID, GOOGLE_SCOPE_USERINFO_EMAIL, _READONLY, _SEND}))
        ]
        assert authorize_query["access_type"] == ["offline"]
        assert authorize_query["prompt"] == ["consent"]
        assert authorize_query["login_hint"] == ["owner@example.com"]
        assert "include_granted_scopes" not in authorize_query
        assert auth_result.account_subject == "google-sub-0001"
        assert auth_result.account_label == "owner@example.com"
        assert auth_result.auth_method is ConnectorAuthMethod.OAUTH_PKCE
        # Only the scopes Google actually returned are recorded; gmail.send was not granted.
        assert auth_result.granted_scopes == tuple(sorted({"openid", GOOGLE_SCOPE_USERINFO_EMAIL, _READONLY}))
        assert auth_result.credential.refresh_token == "stub-refresh-token-0001"
        assert (
            stub.requests_for(route="GET /v1/userinfo")[-1].authorization == "Bearer stub-access-token-0001"
        )

        hostile_userinfo: list[tuple[StubGoogleResponseDAO, str]] = [
            (google_userinfo_response(sub=None), "missing_google_identity"),
            (google_userinfo_response(sub="\x00sub"), "missing_google_identity"),
            (google_userinfo_response(email="a@@b"), "missing_google_identity"),
            (google_userinfo_response(email="a@"), "missing_google_identity"),
            (google_userinfo_response(email=" owner@example.com\n"), "missing_google_identity"),
            (google_userinfo_response(email_verified=False), "unverified_google_email"),
            (google_userinfo_response(email_verified=1), "unverified_google_email"),
            (google_userinfo_response(email_verified="true"), "unverified_google_email"),
            (google_userinfo_response(email_verified="yes"), "unverified_google_email"),
            (StubGoogleResponseDAO(status=500, json_body={"error": "boom"}), "userinfo_failed"),
            (StubGoogleResponseDAO(json_body=["not", "an", "object"]), "userinfo_failed"),
            (StubGoogleResponseDAO(raw_body=b"{not json"), "userinfo_failed"),
        ]
        for userinfo_response, error_code in hostile_userinfo:
            stub.script(route="GET /v1/userinfo", responses=[userinfo_response])
            with pytest.raises(ConnectorAuthError, match=error_code):
                await helper.authenticate(request=_auth_request(), callbacks=LoopbackRedirectCallbacks())
        assert stub.requests_for(route="GET /gmail/v1/users/me/profile") == []
        await helper.close()


async def test_google_auth_helper_refresh_revoke_and_client_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refresh scope/expiry/omission semantics, error mapping, idempotent revoke and owned-only close."""
    monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_ID", "stub-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_SECRET", "stub-client-secret-0001")
    credential: ProviderCredentialDAO = ProviderCredentialDAO(
        credential_version=3,
        access_token="old-access-token-0001",
        refresh_token="old-refresh-token-0001",
        token_type="Bearer",
    )
    context: ConnectorExecutionContextDAO = _build_context(credential=credential)
    async with StubGoogleServer() as stub:
        helper: GoogleAuthHelper = build_stub_google_auth_helper(stub=stub)

        stub.script(route="POST /token", responses=[google_token_response(scope=None, refresh_token=None)])
        before: datetime = datetime.now(timezone.utc)
        token_only = await helper.refresh(context=context)
        assert token_only.credential.credential_version == 4
        assert token_only.credential.access_token == "stub-access-token-0001"
        assert token_only.credential.refresh_token == "old-refresh-token-0001"
        assert token_only.granted_scopes is None
        assert token_only.expires_at is not None
        assert before + timedelta(seconds=3590) < token_only.expires_at < before + timedelta(seconds=3700)
        refresh_form: dict[str, str] = stub.requests_for(route="POST /token")[-1].form
        assert refresh_form == {
            "grant_type": "refresh_token",
            "refresh_token": "old-refresh-token-0001",
            "client_id": "stub-client-id.apps.googleusercontent.com",
            "client_secret": "stub-client-secret-0001",
        }

        stub.script(route="POST /token", responses=[google_token_response(scope="  ")])
        assert (await helper.refresh(context=context)).granted_scopes == ()
        stub.script(
            route="POST /token", responses=[google_token_response(scope=f"{_SEND} {_READONLY} {_SEND}")]
        )
        assert (await helper.refresh(context=context)).granted_scopes == (_READONLY, _SEND)

        error_cases: list[tuple[StubGoogleResponseDAO, type[Exception], str]] = [
            (
                StubGoogleResponseDAO(status=400, json_body={"error": "invalid_grant"}),
                ConnectorReauthRequiredError,
                "invalid_grant",
            ),
            (
                StubGoogleResponseDAO(status=401, json_body={"error": "unauthorized"}),
                ConnectorReauthRequiredError,
                "invalid_grant",
            ),
            (
                StubGoogleResponseDAO(status=503, json_body={}),
                ConnectorTransportError,
                "refresh_transport_error",
            ),
            (
                StubGoogleResponseDAO(delay_seconds=3.0, json_body={}),
                ConnectorTransportError,
                "refresh_transport_error",
            ),
            (StubGoogleResponseDAO(raw_body=b"<html>"), ConnectorAuthError, "malformed_refresh_response"),
            (
                StubGoogleResponseDAO(json_body={"access_token": "short"}),
                ConnectorAuthError,
                "malformed_refresh_response",
            ),
            (
                StubGoogleResponseDAO(json_body={"access_token": "stub-access-token-0009", "expires_in": 0}),
                ConnectorAuthError,
                "malformed_refresh_response",
            ),
            (
                StubGoogleResponseDAO(
                    json_body={"access_token": "stub-access-token-0009", "expires_in": "soon"}
                ),
                ConnectorAuthError,
                "malformed_refresh_response",
            ),
        ]
        for response, error_type, error_code in error_cases:
            stub.script(route="POST /token", responses=[response])
            with pytest.raises(error_type, match=error_code):
                await helper.refresh(context=context)

        without_refresh_token: ConnectorExecutionContextDAO = _build_context(
            credential=ProviderCredentialDAO(access_token="old-access-token-0001")
        )
        token_requests_before: int = len(stub.requests_for(route="POST /token"))
        with pytest.raises(ConnectorReauthRequiredError, match="missing_refresh_token"):
            await helper.refresh(context=without_refresh_token)
        assert len(stub.requests_for(route="POST /token")) == token_requests_before

        stub.script(route="POST /revoke", responses=[StubGoogleResponseDAO(status=200, json_body={})])
        await helper.revoke(context=context)
        assert stub.requests_for(route="POST /revoke")[-1].form == {"token": "old-refresh-token-0001"}
        await helper.revoke(context=without_refresh_token)
        assert stub.requests_for(route="POST /revoke")[-1].form == {"token": "old-access-token-0001"}
        stub.script(
            route="POST /revoke",
            responses=[StubGoogleResponseDAO(status=400, json_body={"error": "invalid_token"})],
        )
        await helper.revoke(context=context)
        for failing_revoke in (
            StubGoogleResponseDAO(status=400, json_body={"error": "invalid_request"}),
            StubGoogleResponseDAO(status=500, json_body={}),
        ):
            stub.script(route="POST /revoke", responses=[failing_revoke])
            with pytest.raises(ConnectorTransportError, match="revoke_failed"):
                await helper.revoke(context=context)

        await helper.close()
        await helper.close()

        async with aiohttp.ClientSession() as borrowed_session:
            borrowing_helper: GoogleAuthHelper = build_stub_google_auth_helper(
                stub=stub, http_client=borrowed_session
            )
            stub.script(route="POST /revoke", responses=[StubGoogleResponseDAO(status=200, json_body={})])
            await borrowing_helper.revoke(context=context)
            await borrowing_helper.close()
            assert not borrowed_session.closed
