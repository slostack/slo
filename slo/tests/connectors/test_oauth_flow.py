"""Strict connector OAuth callback parsing and provider-profile contracts."""

from __future__ import annotations

import asyncio
from urllib.parse import urlencode, urlsplit

import aiohttp
import pytest

from src.auth.browser_host import BrowserHost
from src.auth.oauth_errors import OAuthStateError
from src.auth.oauth_flow import AuthorizationResponseParser
from src.connectors.auth.oauth import ConnectorOAuthFlow
from src.connectors.auth.providers import OAuthProviderRegistry
from src.connectors.dao import OAuthProviderConfigDAO
from src.connectors.errors import ConnectorAuthError, ConnectorConfigError
from src.connectors.redactor import SecretRedactor
from src.connectors.protocol import AuthCallbacksProtocol
from src.auth.oauth_flow import AuthorizationPresentationDAO
from tests.connectors._fakes import StubIdentityProvider


class LoopbackAuthorizationCallbacks:
    """Drive authorization through the real loopback redirect and leave manual input pending."""

    def __init__(self) -> None:
        """Start with an unset presentation signal and no captured URL."""
        self.presentation_ready: asyncio.Event = asyncio.Event()
        self.presentation: AuthorizationPresentationDAO | None = None
        self.manual_wait_cancelled: bool = False

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Follow the stub IdP redirect into the live loopback listener."""
        self.presentation = presentation
        self.presentation_ready.set()
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=presentation.authorize_url, allow_redirects=True) as response:
                assert response.status == 200

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Reject unused secret input in this OAuth callback fixture."""
        raise AssertionError("OAuth flow unexpectedly prompted for a secret")

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: str | None = None) -> str:
        """Reject unused text input in this OAuth callback fixture."""
        raise AssertionError("OAuth flow unexpectedly prompted for text")

    async def wait_for_manual_response(self) -> str:
        """Stay cancellably idle while the real loopback callback completes."""
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.manual_wait_cancelled = True
            raise
        raise AssertionError("Manual response unexpectedly completed")


class PendingAuthorizationCallbacks(LoopbackAuthorizationCallbacks):
    """Keep both callback channels idle until the caller cancels authentication."""

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Publish the presentation signal without following the authorization URL."""
        self.presentation = presentation
        self.presentation_ready.set()


async def test_strict_connector_redirect_parser_and_legacy_llm_compatibility() -> None:
    """Require exact redirect and state for connectors without changing legacy code parsing."""
    expected_redirect_uri: str = "http://127.0.0.1:43127/callback"
    expected_state: str = "connector-state"
    valid_response: str = (
        f"{expected_redirect_uri}?{urlencode({'code': 'auth-code-123', 'state': expected_state})}"
    )

    authorization_code = AuthorizationResponseParser.parse_strict(
        authorization_response=valid_response,
        expected_state=expected_state,
        expected_redirect_uri=expected_redirect_uri,
    )
    assert authorization_code.code == "auth-code-123"

    invalid_redirects: tuple[str, ...] = (
        expected_redirect_uri,
        f"{expected_redirect_uri}?code=auth-code-123",
        f"{expected_redirect_uri}?code=&state={expected_state}",
        f"{expected_redirect_uri}?code=auth-code-123&state=",
        f"{expected_redirect_uri}?code=first-code&code=second-code&state={expected_state}",
        f"{expected_redirect_uri}?code=auth-code-123&state=first&state=second",
        f"{expected_redirect_uri}?error=access_denied&code=auth-code-123&state={expected_state}",
        f"https://127.0.0.1:43127/callback?code=auth-code-123&state={expected_state}",
        f"http://localhost:43127/callback?code=auth-code-123&state={expected_state}",
        f"http://127.0.0.1:43128/callback?code=auth-code-123&state={expected_state}",
        f"http://127.0.0.1:43127/other?code=auth-code-123&state={expected_state}",
        f"{expected_redirect_uri}?code=auth-code-123&state=wrong-state",
    )
    for authorization_response in invalid_redirects:
        with pytest.raises((OAuthStateError, ValueError)):
            AuthorizationResponseParser.parse_strict(
                authorization_response=authorization_response,
                expected_state=expected_state,
                expected_redirect_uri=expected_redirect_uri,
            )

    legacy_authorization_code = AuthorizationResponseParser.parse(
        authorization_response="bare-code-123",
        expected_state="legacy-state",
    )
    assert legacy_authorization_code.code == "bare-code-123"


async def test_connector_oauth_flow_exchanges_loopback_code_and_joins_manual_wait() -> None:
    """Exchange a local IdP code and release both callback channels before returning."""
    async with StubIdentityProvider() as identity_provider:
        provider_config: OAuthProviderConfigDAO = OAuthProviderConfigDAO(
            provider_key="fake_idp",
            authorize_url=f"{identity_provider.base_url}/authorize",
            token_url=f"{identity_provider.base_url}/token",
            client_id="local-client",
            client_secret="fake-client-secret",
            requires_client_secret=True,
        )
        callbacks: LoopbackAuthorizationCallbacks = LoopbackAuthorizationCallbacks()
        redactor: SecretRedactor = SecretRedactor(extra_raw_secrets=["fake-client-secret"])
        with redactor.activate():
            token_exchange = await ConnectorOAuthFlow(
                provider_config=provider_config,
                browser_host=BrowserHost(environment={}, platform="linux"),
                graphical_timeout_seconds=2.0,
                manual_timeout_seconds=2.0,
            ).authenticate(requested_scopes=("profile.read",), callbacks=callbacks)
        assert token_exchange.access_token.startswith("stub-access-token-")
        assert token_exchange.granted_scopes == ("profile.read",)
        assert callbacks.manual_wait_cancelled
        assert callbacks.presentation is not None
        redirect_uri: str = callbacks.presentation.redirect_uri
        callback_parts = urlsplit(redirect_uri)
        with pytest.raises(OSError):
            await asyncio.open_connection(host=callback_parts.hostname, port=callback_parts.port)
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=f"{identity_provider.base_url}/stats") as response:
                stats = await response.json()
        assert stats["authorization_grants"] == 1
        assert stats["refresh_grants"] == 0
        assert "fake-client-secret" not in redactor.redact_text(text="fake-client-secret")


async def test_connector_oauth_flow_cancel_settles_listener_and_callback_tasks() -> None:
    """Cancel SSH authorization and verify loopback listener and response tasks are joined."""
    provider_config: OAuthProviderConfigDAO = OAuthProviderConfigDAO(
        provider_key="fake_idp",
        authorize_url="https://example.test/authorize",
        token_url="https://example.test/token",
        client_id="local-client",
    )
    callbacks: PendingAuthorizationCallbacks = PendingAuthorizationCallbacks()
    authentication_task: asyncio.Task[object] = asyncio.create_task(
        ConnectorOAuthFlow(
            provider_config=provider_config,
            browser_host=BrowserHost(environment={}, platform="linux"),
            manual_timeout_seconds=30.0,
        ).authenticate(requested_scopes=(), callbacks=callbacks)
    )
    await asyncio.wait_for(callbacks.presentation_ready.wait(), timeout=2.0)
    assert callbacks.presentation is not None
    callback_parts = urlsplit(callbacks.presentation.redirect_uri)
    authentication_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(authentication_task, timeout=2.0)
    with pytest.raises(OSError):
        await asyncio.open_connection(host=callback_parts.hostname, port=callback_parts.port)


def test_google_oauth_profile_uses_offline_pkce_without_granted_scope_override(monkeypatch) -> None:
    """Build the configured Google profile at call time with only approved consent params."""
    monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_ID", "google-client-id")
    monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_SECRET", "")
    provider_config: OAuthProviderConfigDAO = OAuthProviderRegistry().get_provider_config(
        provider_key="google"
    )
    assert provider_config.extra_authorize_params == {"access_type": "offline", "prompt": "consent"}
    assert "include_granted_scopes" not in provider_config.extra_authorize_params
    monkeypatch.delenv("SLO_GOOGLE_OAUTH_CLIENT_ID")
    with pytest.raises(ConnectorConfigError, match="oauth_client_id_missing"):
        OAuthProviderRegistry().get_provider_config(provider_key="google")
    with pytest.raises(ConnectorConfigError, match="unknown_oauth_provider"):
        OAuthProviderRegistry().get_provider_config(provider_key="unknown_provider")
