"""Inert connector adapters and a loopback OAuth identity provider for tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from src.auth.browser_host import BrowserHost
from src.connectors.auth.oauth import ConnectorOAuthFlow
from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    AuthResultDAO,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorTransportMode,
    OAuthProviderConfigDAO,
    PreparedActionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorBusyError,
    ConnectorReauthRequiredError,
    ConnectorRevokeUnsupportedError,
)
from src.connectors.protocol import AuthCallbacksProtocol


class FakeOAuthConnector:
    """Authenticate with the per-test local IdP without reading config in its constructor."""

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Return the synthetic OAuth connector descriptor."""
        return ConnectorDescriptorDAO(
            connector_id="fake_oauth",
            display_name="Fake OAuth",
            provider_key="fake_idp",
            supported_auth_methods=(ConnectorAuthMethod.OAUTH_PKCE,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
            default_scopes=("fake.read", "fake.write"),
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Return the empty action set used by the foundation fake."""
        return ()

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Run PKCE against the test-owned local identity provider."""
        provider_url: str = self._provider_url()
        provider_config: OAuthProviderConfigDAO = self._build_provider_config(provider_url=provider_url)
        oauth_flow: ConnectorOAuthFlow = ConnectorOAuthFlow(
            provider_config=provider_config,
            browser_host=BrowserHost(environment={}, platform="linux"),
        )
        token_exchange = await oauth_flow.authenticate(
            requested_scopes=request.requested_scopes,
            callbacks=callbacks,
        )
        return AuthResultDAO(
            account_label="Fake IdP account",
            account_subject=os.environ.get("FAKE_CONNECTOR_ACCOUNT_SUBJECT", "fake-account-subject"),
            auth_method=ConnectorAuthMethod.OAUTH_PKCE,
            transport_mode=ConnectorTransportMode.NATIVE,
            granted_scopes=token_exchange.granted_scopes or request.requested_scopes,
            expires_at=token_exchange.expires_at,
            credential=ProviderCredentialDAO(
                access_token=token_exchange.access_token,
                refresh_token=token_exchange.refresh_token,
                token_type=token_exchange.token_type,
            ),
        )

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Rotate tokens through the local IdP, optionally holding its refresh lock at a test barrier."""
        await self._wait_for_refresh_barrier()
        provider_config: OAuthProviderConfigDAO = self._build_provider_config(
            provider_url=self._provider_url()
        )
        token_exchange = await ConnectorOAuthFlow(
            provider_config=provider_config,
            browser_host=BrowserHost(environment={}, platform="linux"),
        ).refresh_access_token(refresh_token=context.credential.refresh_token or "")
        return RefreshResultDAO(
            credential=ProviderCredentialDAO(
                access_token=token_exchange.access_token,
                refresh_token=token_exchange.refresh_token,
                token_type=token_exchange.token_type,
            ),
            expires_at=token_exchange.expires_at,
            granted_scopes=token_exchange.granted_scopes,
        )

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Revoke the local test refresh token without logging request or response bodies."""
        revoke_url: str = f"{self._provider_url()}/revoke"
        try:
            async with aiohttp.ClientSession() as http_session:
                async with http_session.post(
                    url=revoke_url,
                    data={"token": context.credential.refresh_token or context.credential.access_token or ""},
                ) as response:
                    if response.status >= 400:
                        raise ConnectorAuthError("fake_revoke_failed")
        except aiohttp.ClientError as error:
            raise ConnectorAuthError("fake_revoke_failed") from error

    async def prepare_action(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Mapping[str, object],
    ) -> AdapterPreparedActionDAO:
        """Reject action preparation because the OAuth test adapter has no actions."""
        raise NotImplementedError

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Reject action execution because the OAuth test adapter has no actions."""
        raise NotImplementedError

    async def close(self) -> None:
        """Close the fake adapter, which owns no persistent clients."""
        return None

    @staticmethod
    async def _wait_for_refresh_barrier() -> None:
        """Pause a real refresh call at an optional filesystem barrier owned by a process test."""
        barrier_dir_text: Optional[str] = os.environ.get("FAKE_CONNECTOR_REFRESH_BARRIER_DIR")
        if barrier_dir_text is None:
            return
        barrier_dir: Path = Path(barrier_dir_text)
        barrier_dir.mkdir(parents=True, exist_ok=True)
        (barrier_dir / f"refresh_started-{os.getpid()}").write_text("started", encoding="utf-8")
        release_path: Path = barrier_dir / "release"
        async with asyncio.timeout(20.0):
            while not release_path.exists():
                await asyncio.sleep(0.01)

    @staticmethod
    def _provider_url() -> str:
        """Read the stub IdP address at operation time, never during inert construction."""
        provider_url: Optional[str] = os.environ.get("FAKE_CONNECTOR_IDP_URL")
        if provider_url is None:
            raise ConnectorAuthError("fake_identity_provider_not_configured")
        return provider_url.rstrip("/")

    @staticmethod
    def _build_provider_config(*, provider_url: str) -> OAuthProviderConfigDAO:
        """Build a local-only provider profile with safe non-secret credentials."""
        return OAuthProviderConfigDAO(
            provider_key="fake_idp",
            authorize_url=f"{provider_url}/authorize",
            token_url=f"{provider_url}/token",
            revoke_url=f"{provider_url}/revoke",
            client_id="fake-client-id",
            client_secret="fake-client-secret",
            requires_client_secret=True,
            callback_port=0,
        )


class FakeDriveOAuthConnector(FakeOAuthConnector):
    """Describe a sibling connector sharing the synthetic fake provider account."""

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Return the fake provider's Drive-like connector with an independent identifier."""
        return super().descriptor().model_copy(update={"connector_id": "fake_drive"})


class ActivatingConstructorConnector(FakeOAuthConnector):
    """Touch only the test-provided path to expose constructor side effects."""

    def __init__(self) -> None:
        """Create the marker requested through the isolated test environment."""
        activation_path: Optional[str] = os.environ.get("FAKE_CONNECTOR_ACTIVATION_PATH")
        if activation_path is None:
            raise RuntimeError("activation path missing")
        Path(activation_path).write_text("constructed", encoding="utf-8")


class NotAConnector:
    """Importable type that deliberately does not implement the adapter protocol."""


class FakeSessionConnector:
    """Describe an inert native-session connector used for teardown and promotion tests."""

    class _UnconfirmedCancellation(asyncio.CancelledError):
        """Represent cancellation whose native client has not confirmed closure."""

        native_close_confirmed: bool = False

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Return the synthetic local-session connector descriptor."""
        return ConnectorDescriptorDAO(
            connector_id="fake_session",
            display_name="Fake session",
            provider_key="fake_session",
            supported_auth_methods=(ConnectorAuthMethod.TDLIB_PHONE,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
            uses_local_session_dir=True,
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Return the empty action set used by the foundation fake."""
        return ()

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Prompt through the injected callback and write a marker into the staging directory."""
        phone_number: str = await callbacks.prompt_text(
            prompt_label="Phone number",
            field_name="phone_number",
        )
        staging_session_dir: Optional[str] = request.staging_session_dir
        if staging_session_dir is None:
            raise ConnectorAuthError("staging_session_dir_missing")
        provider_sessions_root: Path = (
            Path(os.environ.get("SLO_CONNECTORS_DIR", "")) / "sessions" / request.provider_key
        )
        staging_path: Path = provider_sessions_root / staging_session_dir
        staging_path.mkdir(mode=0o700, exist_ok=True)
        marker_path: Path = staging_path / "session.marker"
        session_fingerprint: str = hashlib.sha256(phone_number.encode("utf-8")).hexdigest()
        marker_path.write_text(f"session:{session_fingerprint}", encoding="utf-8")
        failure_mode: object = request.config.get("fake_failure")
        if failure_mode == "auth_error_unconfirmed":
            raise ConnectorBusyError("native_close_timeout", native_close_confirmed=False)
        if failure_mode == "cancel_unconfirmed":
            raise self._UnconfirmedCancellation()
        return AuthResultDAO(
            account_label=f"Fake session {phone_number[-4:]}",
            account_subject="fake-session-subject",
            auth_method=ConnectorAuthMethod.TDLIB_PHONE,
            transport_mode=ConnectorTransportMode.NATIVE,
            credential=ProviderCredentialDAO(session_key=f"fake-session-{session_fingerprint}"),
        )

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Refuse refresh because native-session tests do not model token refresh."""
        raise ConnectorReauthRequiredError("fake_session_refresh_unsupported")

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Refuse remote revoke because fake native sessions have no provider endpoint."""
        raise ConnectorRevokeUnsupportedError("fake_session_revoke_unsupported")

    async def prepare_action(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Mapping[str, object],
    ) -> AdapterPreparedActionDAO:
        """Reject action preparation because fake native sessions have no actions."""
        raise NotImplementedError

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Reject action execution because fake native sessions have no actions."""
        raise NotImplementedError

    async def close(self) -> None:
        """Close the fake native session without external resources."""
        return None


class StubIdentityProvider:
    """Serve isolated OAuth grants and revocation stats through real loopback HTTP."""

    def __init__(self) -> None:
        """Initialize test-owned grant counters before binding the local server."""
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._base_url: Optional[str] = None
        self._authorization_codes_issued: int = 0
        self._authorization_grants: int = 0
        self._refresh_grants: int = 0
        self._revocations: int = 0
        self._requested_scopes_by_code: dict[str, str] = {}
        self._granted_scopes_by_refresh_token: dict[str, str] = {}

    async def __aenter__(self) -> "StubIdentityProvider":
        """Bind the stub IdP to an ephemeral loopback port."""
        app: web.Application = web.Application()
        app.router.add_get("/authorize", self._authorize)
        app.router.add_post("/token", self._token)
        app.router.add_post("/revoke", self._revoke)
        app.router.add_get("/stats", self._stats)
        self._runner = web.AppRunner(app=app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(runner=self._runner, host="127.0.0.1", port=0)
        await self._site.start()
        callback_server: Any = self._site._server
        if callback_server is None or not callback_server.sockets:
            raise RuntimeError("Stub identity provider did not bind a socket")
        port: int = int(callback_server.sockets[0].getsockname()[1])
        self._base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        """Close the local IdP listener after all test operations finish."""
        if self._runner is not None:
            await self._runner.cleanup()

    @property
    def base_url(self) -> str:
        """Return the bound loopback URL for an adapter's operation-time configuration."""
        if self._base_url is None:
            raise RuntimeError("Stub identity provider is not running")
        return self._base_url

    async def _authorize(self, request: web.Request) -> web.Response:
        """Redirect one authorization request to its supplied loopback callback."""
        redirect_uri: str = request.query.get("redirect_uri", "")
        state: str = request.query.get("state", "")
        authorization_code: str = f"stub-code-{self._authorization_codes_issued + 1:04d}"
        self._authorization_codes_issued += 1
        self._requested_scopes_by_code[authorization_code] = request.query.get("scope", "")
        callback_url: str = f"{redirect_uri}?{urlencode({'code': authorization_code, 'state': state})}"
        raise web.HTTPFound(location=callback_url)

    async def _token(self, request: web.Request) -> web.Response:
        """Issue deterministic safe test token strings and count grant types."""
        form_values: Any = await request.post()
        grant_type: str = str(form_values.get("grant_type", ""))
        if grant_type == "authorization_code":
            self._authorization_grants += 1
            granted_scopes: str = self._requested_scopes_by_code.get(
                str(form_values.get("code", "")), "fake.read fake.write"
            )
        elif grant_type == "refresh_token":
            self._refresh_grants += 1
            granted_scopes = self._granted_scopes_by_refresh_token.get(
                str(form_values.get("refresh_token", "")), "fake.read fake.write"
            )
        else:
            return web.json_response({"error": "unsupported_grant_type"}, status=400)
        grant_number: int = self._refresh_grants + self._authorization_grants
        refresh_token: str = f"stub-refresh-token-{grant_number:04d}"
        self._granted_scopes_by_refresh_token[refresh_token] = granted_scopes
        return web.json_response(
            {
                "access_token": f"stub-access-token-{grant_number:04d}",
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": granted_scopes,
            }
        )

    async def _revoke(self, request: web.Request) -> web.Response:
        """Count a token revocation without retaining its request value."""
        await request.post()
        self._revocations += 1
        return web.Response(status=200)

    async def _stats(self, request: web.Request) -> web.Response:
        """Return aggregate grant and revoke counts without token material."""
        return web.json_response(
            {
                "authorization_grants": self._authorization_grants,
                "refresh_grants": self._refresh_grants,
                "revocations": self._revocations,
            }
        )
