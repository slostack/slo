"""Strict loopback PKCE OAuth flow for connector adapters."""

from __future__ import annotations

import asyncio
import errno
import time
import webbrowser
from collections.abc import Mapping
from contextlib import suppress
from types import MappingProxyType
from datetime import datetime, timedelta, timezone
from types import TracebackType
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from pydantic import ValidationError

from config.cfg import cfg
from src.auth.browser_host import BrowserHost
from src.auth.oauth_errors import OAuthStateError
from src.auth.oauth_flow import (
    AuthorizationCodeDAO,
    AuthorizationPresentationDAO,
    AuthorizationResponseParser,
)
from src.auth.pkce import code_challenge_s256, generate_code_verifier, generate_state
from src.connectors.dao import OAuthProviderConfigDAO, OAuthTokenExchangeDAO
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorTransportError,
)
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.redactor import SecretRedactor

_DEFAULT_GRAPHICAL_TIMEOUT_SECONDS: float = 60.0
_DEFAULT_MANUAL_TIMEOUT_SECONDS: float = 900.0
_DEFAULT_HTTP_TIMEOUT_SECONDS: float = 30.0


class ConnectorOAuthFlow:
    """Own one strict OAuth attempt from callback presentation through token exchange."""

    def __init__(
        self,
        *,
        provider_config: OAuthProviderConfigDAO,
        browser_host: Optional[BrowserHost] = None,
        graphical_timeout_seconds: float = _DEFAULT_GRAPHICAL_TIMEOUT_SECONDS,
        manual_timeout_seconds: float = _DEFAULT_MANUAL_TIMEOUT_SECONDS,
        http_timeout_seconds: float = _DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        """Capture one provider profile and bounded timeouts without performing I/O."""
        self._provider_config: OAuthProviderConfigDAO = provider_config
        self._browser_host: BrowserHost = browser_host or BrowserHost.current()
        self._graphical_timeout_seconds: float = float(
            cfg("SLO_OAUTH_TIMEOUT_SECONDS") or graphical_timeout_seconds
        )
        self._manual_timeout_seconds: float = float(
            cfg("SLO_OAUTH_MANUAL_TIMEOUT_SECONDS") or manual_timeout_seconds
        )
        self._http_timeout_seconds: float = http_timeout_seconds

    async def authenticate(
        self,
        *,
        requested_scopes: tuple[str, ...],
        callbacks: AuthCallbacksProtocol,
        extra_authorize_params: Mapping[str, str] = MappingProxyType({}),
    ) -> OAuthTokenExchangeDAO:
        """Authenticate with PKCE and a strict loopback-or-manual redirect.

        WHO: Connector adapters call this during their authenticate operation.
        WHEN: After service eligibility and before credentials are committed.
        DATA FLOW: Presents an authorization URL, validates callback code/state, then posts a form to the provider.
        LIFETIME: Owns the listener and response tasks until completion, failure, timeout or cancellation.

        Args:
            requested_scopes (tuple[str, ...]): Scopes requested from the provider.
            callbacks (AuthCallbacksProtocol): UI-owned presentation and interruptible input callbacks.
            extra_authorize_params (Mapping[str, str], optional): Safe provider-specific query values. Defaults to ``{}``.

        Returns:
            OAuthTokenExchangeDAO: Validated access/refresh tokens and granted scopes.

        Raises:
            ConnectorAuthError: The redirect, state, callback deadline or provider authorization is invalid.
            ConnectorTransportError: The provider token endpoint cannot be reached or returns a server failure.
            ConnectorConfigError: The token response violates its typed contract.
            asyncio.CancelledError: The attempt is cancelled after its listener and callback tasks settle.
        """
        verifier: str = generate_code_verifier()
        state: str = generate_state()
        redactor: Optional[SecretRedactor] = SecretRedactor.active()
        self._register_pkce_secrets(redactor=redactor, verifier=verifier, state=state)
        async with _ConnectorCallbackListener(provider_config=self._provider_config) as callback_listener:
            presentation: AuthorizationPresentationDAO = self._build_authorization_presentation(
                verifier=verifier,
                state=state,
                redirect_uri=callback_listener.redirect_uri,
                requested_scopes=requested_scopes,
                extra_authorize_params=extra_authorize_params,
            )
            is_graphical_host: bool = self._browser_host.can_open_graphical_browser()
            await callbacks.present_authorization(
                presentation=presentation, is_graphical_host=is_graphical_host
            )
            browser_task: Optional[asyncio.Task[None]] = self._launch_browser(
                authorize_url=presentation.authorize_url, is_graphical_host=is_graphical_host
            )
            try:
                authorization_code: AuthorizationCodeDAO = await self._wait_for_authorization_code(
                    callback_listener=callback_listener,
                    callbacks=callbacks,
                    state=state,
                )
            finally:
                await self._cancel_task(task=browser_task)
            self._register_secret(redactor=redactor, secret=authorization_code.code)
            return await self._exchange_authorization_code(
                authorization_code=authorization_code,
                verifier=verifier,
                redirect_uri=callback_listener.redirect_uri,
                redactor=redactor,
            )

    async def refresh_access_token(self, *, refresh_token: str) -> OAuthTokenExchangeDAO:
        """Exchange one refresh token using the configured provider's form endpoint."""
        self._register_secret(redactor=SecretRedactor.active(), secret=refresh_token)
        form_values: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self._provider_config.client_id,
        }
        if self._provider_config.client_secret is not None:
            form_values["client_secret"] = self._provider_config.client_secret
        return await self._post_token_form(form_values=form_values, redactor=SecretRedactor.active())

    def _build_authorization_presentation(
        self,
        *,
        verifier: str,
        state: str,
        redirect_uri: str,
        requested_scopes: tuple[str, ...],
        extra_authorize_params: Mapping[str, str],
    ) -> AuthorizationPresentationDAO:
        """Build a PKCE authorization URL without logging or persisting it."""
        challenge: str = code_challenge_s256(verifier=verifier)
        authorize_params: dict[str, str] = {
            **self._provider_config.extra_authorize_params,
            **dict(extra_authorize_params),
            "response_type": "code",
            "client_id": self._provider_config.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if requested_scopes:
            authorize_params["scope"] = " ".join(requested_scopes)
        return AuthorizationPresentationDAO(
            authorize_url=f"{self._provider_config.authorize_url}?{urlencode(authorize_params)}",
            redirect_uri=redirect_uri,
            instructions="Open the authorization URL and return here after approval.",
        )

    async def _wait_for_authorization_code(
        self,
        *,
        callback_listener: "_ConnectorCallbackListener",
        callbacks: AuthCallbacksProtocol,
        state: str,
    ) -> AuthorizationCodeDAO:
        """Race validated loopback and manual redirects, joining the losing task."""
        callback_task: asyncio.Task[str] = asyncio.create_task(callback_listener.wait_for_redirect())
        manual_task: asyncio.Task[str] = asyncio.create_task(callbacks.wait_for_manual_response())
        timeout_seconds: float = (
            self._graphical_timeout_seconds
            if self._browser_host.can_open_graphical_browser()
            else self._manual_timeout_seconds
        )
        try:
            async with asyncio.timeout(timeout_seconds):
                done, _pending = await asyncio.wait(
                    (callback_task, manual_task), return_when=asyncio.FIRST_COMPLETED
                )
                response_url: str = next(iter(done)).result()
            return AuthorizationResponseParser.parse_strict(
                authorization_response=response_url,
                expected_state=state,
                expected_redirect_uri=callback_listener.redirect_uri,
            )
        except OAuthStateError as error:
            raise ConnectorAuthError("oauth_state_mismatch") from error
        except asyncio.TimeoutError as error:
            raise ConnectorAuthError("oauth_timeout") from error
        except ValueError as error:
            raise ConnectorAuthError("oauth_callback_invalid") from error
        finally:
            await asyncio.gather(
                self._cancel_task(task=callback_task),
                self._cancel_task(task=manual_task),
            )

    async def _exchange_authorization_code(
        self,
        *,
        authorization_code: AuthorizationCodeDAO,
        verifier: str,
        redirect_uri: str,
        redactor: Optional[SecretRedactor],
    ) -> OAuthTokenExchangeDAO:
        """Post authorization code and PKCE verifier as a form body."""
        form_values: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": authorization_code.code,
            "redirect_uri": redirect_uri,
            "client_id": self._provider_config.client_id,
            "code_verifier": verifier,
        }
        if self._provider_config.client_secret is not None:
            form_values["client_secret"] = self._provider_config.client_secret
        return await self._post_token_form(form_values=form_values, redactor=redactor)

    async def _post_token_form(
        self, *, form_values: Mapping[str, str], redactor: Optional[SecretRedactor]
    ) -> OAuthTokenExchangeDAO:
        """Submit form fields and validate tokens only after provisional values are redacted."""
        timeout: aiohttp.ClientTimeout = aiohttp.ClientTimeout(total=self._http_timeout_seconds)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as http_session:
                async with http_session.post(
                    url=self._provider_config.token_url, data=dict(form_values)
                ) as response:
                    if response.status >= 500:
                        raise ConnectorTransportError("oauth_token_transport_error")
                    if response.status in {400, 401}:
                        error_body: object = await response.json(content_type=None)
                        if isinstance(error_body, dict) and error_body.get("error") == "invalid_grant":
                            raise ConnectorReauthRequiredError("invalid_grant")
                        raise ConnectorAuthError("oauth_token_rejected")
                    if response.status < 200 or response.status >= 300:
                        raise ConnectorTransportError("oauth_token_transport_error")
                    response_json: object = await response.json(content_type=None)
        except (ConnectorTransportError, ConnectorAuthError):
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise ConnectorTransportError("oauth_token_transport_error") from error
        if not isinstance(response_json, dict):
            raise ConnectorConfigError("oauth_token_response_invalid")
        access_token: object = response_json.get("access_token")
        refresh_token: object = response_json.get("refresh_token")
        self._register_secret(redactor=redactor, secret=access_token)
        self._register_secret(redactor=redactor, secret=refresh_token)
        try:
            expires_in: object = response_json.get("expires_in")
            expires_at: Optional[datetime] = None
            if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=float(expires_in))
            if not isinstance(access_token, str):
                raise ConnectorConfigError("oauth_token_response_invalid")
            if refresh_token is not None and not isinstance(refresh_token, str):
                raise ConnectorConfigError("oauth_token_response_invalid")
            return OAuthTokenExchangeDAO(
                access_token=access_token,
                refresh_token=refresh_token,
                token_type=response_json.get("token_type") or "Bearer",
                expires_at=expires_at,
                granted_scopes=self._parse_granted_scopes(scope_value=response_json.get("scope")),
            )
        except (ValidationError, TypeError, ValueError) as error:
            raise ConnectorConfigError("oauth_token_response_invalid") from None

    @staticmethod
    def _parse_granted_scopes(*, scope_value: object) -> Optional[tuple[str, ...]]:
        """Parse OAuth scope text into absent, empty or sorted unique scope values."""
        if scope_value is None:
            return None
        if not isinstance(scope_value, str):
            raise ConnectorConfigError("oauth_scope_response_invalid")
        return tuple(sorted(set(scope_value.split())))

    def _register_pkce_secrets(
        self, *, redactor: Optional[SecretRedactor], verifier: str, state: str
    ) -> None:
        """Register PKCE state and client secret before callbacks or HTTP."""
        for secret in (verifier, state, self._provider_config.client_secret):
            if secret is not None:
                self._register_secret(redactor=redactor, secret=secret)

    @staticmethod
    def _register_secret(*, redactor: Optional[SecretRedactor], secret: object) -> None:
        """Register a nonempty string secret before validation or provider logging."""
        if isinstance(secret, str) and redactor is not None:
            redactor.register_secret(value=secret)

    @staticmethod
    def _launch_browser(*, authorize_url: str, is_graphical_host: bool) -> Optional[asyncio.Task[None]]:
        """Launch a graphical browser without blocking OAuth callback reception."""
        if not is_graphical_host:
            return None
        return asyncio.create_task(ConnectorOAuthFlow._open_browser(authorize_url=authorize_url))

    @staticmethod
    async def _open_browser(*, authorize_url: str) -> None:
        """Open the system browser on a worker thread without retaining a boolean result."""
        await asyncio.to_thread(webbrowser.open, authorize_url)

    @staticmethod
    async def _cancel_task(*, task: Optional[asyncio.Task[object]]) -> None:
        """Cancel and join one operation-owned task before releasing its parent resource."""
        if task is None:
            return
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task


class _ConnectorCallbackListener:
    """Own one 127.0.0.1 listener that captures a complete authorization redirect."""

    def __init__(self, *, provider_config: OAuthProviderConfigDAO) -> None:
        """Retain callback settings until the asynchronous listener starts."""
        self._provider_config: OAuthProviderConfigDAO = provider_config
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._redirect_future: Optional[asyncio.Future[str]] = None
        self._redirect_uri: Optional[str] = None

    @property
    def redirect_uri(self) -> str:
        """Return the exact callback URI after the socket has bound."""
        if self._redirect_uri is None:
            raise RuntimeError("Connector callback URI requested before listener startup")
        return self._redirect_uri

    async def __aenter__(self) -> "_ConnectorCallbackListener":
        """Bind loopback callback and expose its ephemeral redirect URI."""
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        self._redirect_future = loop.create_future()
        callback_app: web.Application = web.Application()
        callback_app.router.add_get(self._provider_config.callback_path, self._capture_redirect)
        self._runner = web.AppRunner(app=callback_app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(
            runner=self._runner,
            host="127.0.0.1",
            port=self._provider_config.callback_port,
        )
        try:
            await self._site.start()
        except OSError as error:
            await self._runner.cleanup()
            if error.errno == errno.EADDRINUSE:
                raise ConnectorAuthError("callback_port_in_use") from error
            raise
        bound_port: int = self._read_bound_port()
        self._redirect_uri = f"http://127.0.0.1:{bound_port}{self._provider_config.callback_path}"
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the loopback listener after code exchange or any failed attempt."""
        if self._runner is not None:
            await self._runner.cleanup()

    async def wait_for_redirect(self) -> str:
        """Wait until one full callback URL has been captured by the listener."""
        if self._redirect_future is None:
            raise RuntimeError("Connector callback listener has not started")
        return await self._redirect_future

    async def _capture_redirect(self, request: web.Request) -> web.Response:
        """Register callback code and state before aiohttp can log the request URL."""
        callback_url: str = str(request.url)
        active_redactor: Optional[SecretRedactor] = SecretRedactor.active()
        self._register_callback_secrets(redactor=active_redactor, request=request)
        if self._redirect_future is not None and not self._redirect_future.done():
            self._redirect_future.set_result(callback_url)
        return web.Response(text="Authorization received. You may close this window.")

    def _register_callback_secrets(self, *, redactor: Optional[SecretRedactor], request: web.Request) -> None:
        """Register every supplied code and state before returning the redirect URL."""
        if redactor is None:
            return
        for query_name in ("code", "state"):
            for query_value in request.query.getall(query_name, []):
                redactor.register_secret(value=query_value)

    def _read_bound_port(self) -> int:
        """Read the OS-assigned port from the running aiohttp site."""
        if self._site is None or self._site._server is None:
            raise RuntimeError("Connector callback server has no bound socket")
        callback_server: Any = self._site._server
        server_sockets = callback_server.sockets
        if not server_sockets:
            raise RuntimeError("Connector callback server has no bound socket")
        return int(server_sockets[0].getsockname()[1])
