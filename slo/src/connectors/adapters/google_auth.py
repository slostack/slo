"""Shared Google OAuth PKCE, OIDC UserInfo, refresh and revoke collaborator.

``GoogleAuthHelper`` is the single owner of Google authentication for every Google connector
(Gmail in 112.a.3, Drive/Docs in 112.a.4). It composes the foundation ``ConnectorOAuthFlow`` for the
strict loopback/manual-paste PKCE exchange and adds the Google-specific rules: explicit cumulative
union re-consent (installed apps cannot use incremental authorization), a verified OIDC ``sub``, truthful
granted scopes, refresh-token semantics and idempotent revocation. It never writes persistence.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from email.headerregistry import Address
from typing import Optional
from urllib.parse import urlparse

import aiohttp
import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

from src.auth.browser_host import BrowserHost
from src.connectors.auth.oauth import ConnectorOAuthFlow
from src.connectors.auth.providers import OAuthProviderRegistry
from src.connectors.dao import (
    AdapterAuthRequestDAO,
    AuthResultDAO,
    ConnectorAuthMethod,
    ConnectorExecutionContextDAO,
    ConnectorTransportMode,
    OAuthProviderConfigDAO,
    OAuthTokenExchangeDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorReauthRequiredError,
    ConnectorTransportError,
)
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.redactor import SecretRedactor

__all__ = [
    "GOOGLE_PROVIDER_KEY",
    "GOOGLE_SCOPE_OPENID",
    "GOOGLE_SCOPE_USERINFO_EMAIL",
    "GOOGLE_USERINFO_URL",
    "GoogleAuthClientConfigDAO",
    "GoogleAuthHelper",
    "GoogleUserInfoDAO",
    "validate_strict_addr_spec",
]

GOOGLE_PROVIDER_KEY: str = "google"
GOOGLE_USERINFO_URL: str = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_SCOPE_OPENID: str = "openid"
GOOGLE_SCOPE_USERINFO_EMAIL: str = "https://www.googleapis.com/auth/userinfo.email"
_MIN_TOKEN_CHARS: int = 6


def _reject_control_characters(*, value: str, message: str) -> str:
    """Reject ASCII control characters (including CR/LF/NUL) and DEL."""
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise ValueError(message)
    return value


def validate_https_or_localhost_url(*, value: str) -> str:
    """Require a hosted https URL (or localhost http for tests) without userinfo, query or fragment.

    Shared by ``GoogleAuthClientConfigDAO`` and the Gmail REST client base URL guard.

    Args:
        value (str): Endpoint URL to validate without network access.

    Returns:
        str: The unchanged admitted URL.

    Raises:
        ValueError: The URL is hostless, uses another scheme, has a bad port, or carries userinfo/query/fragment.
    """
    parsed = urlparse(value)
    try:
        _ = parsed.port
    except ValueError as error:
        raise ValueError("Google endpoint URL has an invalid port") from error
    hostname: Optional[str] = parsed.hostname
    is_local_http: bool = parsed.scheme == "http" and hostname in {"127.0.0.1", "localhost"}
    if (
        not hostname
        or (parsed.scheme != "https" and not is_local_http)
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "Google endpoint URL must have a valid host, use https (or localhost http for tests), "
            "and omit userinfo, query, and fragment"
        )
    return value


def validate_strict_addr_spec(value: str) -> str:
    """Validate one bare RFC 5322 addr-spec (no display name, controls, whitespace, or group syntax).

    Args:
        value (str): Address from verified identity or a parsed mailbox.

    Returns:
        str: RFC-normalized bare address.

    Raises:
        ValueError: The value is not exactly one plain ``local@dotted.domain`` address.
    """
    _reject_control_characters(value=value, message="Email address must not contain control characters")
    if any(character.isspace() for character in value) or any(character in value for character in ",;:<>"):
        raise ValueError("Email address must be a single bare addr-spec without whitespace or separators")
    parts: list[str] = value.split("@")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError("Email address must contain exactly one '@' with non-empty local and domain parts")
    local_part, domain = parts
    try:
        address: Address = Address(username=local_part, domain=domain)
    except (ValueError, IndexError) as error:
        raise ValueError("Invalid RFC 5322 addr-spec") from error
    if "." not in domain or domain.startswith(".") or domain.endswith(".") or ".." in domain:
        raise ValueError("Email domain must be a valid dotted hostname")
    return address.addr_spec


class GoogleAuthClientConfigDAO(BaseModel):
    """Injectable endpoint and timeout configuration for GoogleAuthHelper (shared with 112.a.4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    userinfo_url: str = Field(
        default=GOOGLE_USERINFO_URL, description="OIDC UserInfo endpoint; localhost http allowed for tests."
    )
    token_url_override: Optional[str] = Field(
        default=None, description="Optional test override for the provider profile's token URL."
    )
    revoke_url_override: Optional[str] = Field(
        default=None, description="Optional test override for the provider profile's revoke URL."
    )
    timeout_seconds: float = Field(
        default=30.0, gt=0.0, le=120.0, description="Total timeout for each Google auth HTTP request."
    )

    @field_validator("userinfo_url", "token_url_override", "revoke_url_override")
    @classmethod
    def _validate_endpoint_url(cls, value: Optional[str]) -> Optional[str]:
        """Reject hostless, non-https, credential-bearing, query or fragment URLs."""
        return None if value is None else validate_https_or_localhost_url(value=value)


class GoogleUserInfoDAO(BaseModel):
    """Validated OIDC identity; fails closed on a missing sub, malformed email or non-strict email_verified.

    ``GoogleAuthHelper.fetch_userinfo`` projects only ``sub``, ``email`` and ``email_verified`` from the raw
    UserInfo object before validation, so benign extra claims never reach this ``extra='forbid'`` DAO.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    sub: str = Field(
        min_length=1, max_length=255, description="Stable Google OIDC subject stored as account_subject."
    )
    email: str = Field(
        min_length=3, max_length=320, description="Verified bare addr-spec stored as account_label."
    )
    email_verified: StrictBool = Field(description="Strict JSON boolean; only True is accepted.")

    @field_validator("sub")
    @classmethod
    def _validate_sub(cls, value: str) -> str:
        """Require a control-free, non-blank subject."""
        _reject_control_characters(value=value, message="Google OIDC sub must not contain control characters")
        stripped: str = value.strip()
        if not stripped:
            raise ValueError("Google OIDC sub must be non-empty")
        return stripped

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        """Require one bare addr-spec."""
        return validate_strict_addr_spec(value)

    @model_validator(mode="after")
    def _require_verified_email(self) -> "GoogleUserInfoDAO":
        """Reject identities whose email Google has not verified."""
        if self.email_verified is not True:
            raise ValueError("Google OIDC email_verified must be strictly True")
        return self


class GoogleAuthHelper:
    """Single authoritative Google OAuth PKCE, OIDC UserInfo, refresh, and revoke collaborator."""

    def __init__(
        self,
        *,
        oauth_flow: Optional[ConnectorOAuthFlow] = None,
        provider_registry: Optional[OAuthProviderRegistry] = None,
        config: Optional[GoogleAuthClientConfigDAO] = None,
        http_client: Optional[httpx.AsyncClient | aiohttp.ClientSession] = None,
        browser_host: Optional[BrowserHost] = None,
    ) -> None:
        """Capture collaborators without I/O; an owned HTTP session is created lazily on first use.

        Args:
            oauth_flow (Optional[ConnectorOAuthFlow]): Borrowed, preconfigured strict OAuth flow.
                Defaults to a fresh flow using the resolved provider configuration per authentication.
            provider_registry (Optional[OAuthProviderRegistry]): Google OAuth profile source. Defaults to a new one.
            config (Optional[GoogleAuthClientConfigDAO]): Endpoint overrides and timeout. Defaults to Google URLs.
            http_client (Optional[httpx.AsyncClient | aiohttp.ClientSession]): Borrowed session,
                never closed here. Defaults to None, allocating an owned httpx pool lazily.
            browser_host (Optional[BrowserHost]): Graphical-host detector for the OAuth flow. Defaults to current.
        """
        self._oauth_flow: Optional[ConnectorOAuthFlow] = oauth_flow
        self._provider_registry: OAuthProviderRegistry = provider_registry or OAuthProviderRegistry()
        self._config: GoogleAuthClientConfigDAO = config or GoogleAuthClientConfigDAO()
        self._borrowed_http_client: Optional[httpx.AsyncClient | aiohttp.ClientSession] = http_client
        self._owned_http_client: Optional[httpx.AsyncClient] = None
        self._browser_host: Optional[BrowserHost] = browser_host

    async def authenticate(
        self,
        *,
        request: AdapterAuthRequestDAO,
        callbacks: AuthCallbacksProtocol,
        transport_mode: ConnectorTransportMode = ConnectorTransportMode.NATIVE,
    ) -> AuthResultDAO:
        """Run explicit cumulative union consent and return a verified-identity credential result.

        WHO: Google connector adapters call this from ``ConnectorAdapter.authenticate``.
        WHEN: Inside ``ConnectorService.connect`` after eligibility; nothing is persisted here.
        DATA FLOW: Strict PKCE loopback/manual redirect -> token exchange -> OIDC UserInfo -> AuthResultDAO.

        Args:
            request (AdapterAuthRequestDAO): Service-assembled request carrying the cumulative scope union.
            callbacks (AuthCallbacksProtocol): CLI/TUI presentation and manual-paste callbacks.
            transport_mode (ConnectorTransportMode): Binding transport recorded in the result. Defaults to native.

        Returns:
            AuthResultDAO: OIDC ``sub``/verified email identity, returned scopes only, and the new credential.

        Raises:
            ConnectorConfigError: ``SLO_GOOGLE_OAUTH_CLIENT_ID`` is missing (before any socket opens).
            ConnectorAuthError: The callback, token exchange or UserInfo identity is invalid.
            ConnectorTransportError: The token endpoint is unreachable.
        """
        provider_config: OAuthProviderConfigDAO = self._load_provider_config()
        oauth_flow: ConnectorOAuthFlow = self._oauth_flow or ConnectorOAuthFlow(
            provider_config=provider_config,
            browser_host=self._browser_host,
            http_timeout_seconds=self._config.timeout_seconds,
        )
        token_exchange: OAuthTokenExchangeDAO = await oauth_flow.authenticate(
            requested_scopes=self._build_union_scopes(requested_scopes=request.requested_scopes),
            callbacks=callbacks,
            extra_authorize_params=self._build_login_hint(
                expected_account_label=request.expected_account_label
            ),
        )
        user_info: GoogleUserInfoDAO = await self.fetch_userinfo(access_token=token_exchange.access_token)
        return AuthResultDAO(
            account_label=user_info.email,
            account_subject=user_info.sub,
            auth_method=ConnectorAuthMethod.OAUTH_PKCE,
            transport_mode=transport_mode,
            granted_scopes=token_exchange.granted_scopes or (),
            expires_at=token_exchange.expires_at,
            credential=ProviderCredentialDAO(
                access_token=token_exchange.access_token,
                refresh_token=token_exchange.refresh_token,
                token_type=token_exchange.token_type,
            ),
        )

    async def fetch_userinfo(self, *, access_token: str) -> GoogleUserInfoDAO:
        """Fetch and strictly validate the OIDC identity; never falls back to the Gmail profile.

        Args:
            access_token (str): Freshly exchanged Google access token.

        Returns:
            GoogleUserInfoDAO: Validated ``sub`` and verified email.

        Raises:
            ConnectorAuthError: ``userinfo_failed`` (HTTP/transport/non-object JSON),
                ``unverified_google_email`` or ``missing_google_identity``.
        """
        raw_user_info: dict[str, object] = await self._read_userinfo_object(access_token=access_token)
        if raw_user_info.get("email_verified") is not True:
            raise ConnectorAuthError("unverified_google_email")
        try:
            return GoogleUserInfoDAO.model_validate(
                {key: raw_user_info.get(key) for key in ("sub", "email", "email_verified")}
            )
        except ValidationError:
            raise ConnectorAuthError("missing_google_identity") from None

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Exchange the stored refresh token and return the next credential generation.

        WHO: ``ConnectorTokenRefresher`` through the adapter, under the refresh lock.
        DATA FLOW: Form POST to the token URL; the refresher commits the result by CAS.

        Args:
            context (ConnectorExecutionContextDAO): Committed connection whose credential is refreshed.

        Returns:
            RefreshResultDAO: ``credential_version + 1``; the stored refresh token when Google omits one;
                ``granted_scopes`` is ``None`` when omitted, ``()`` when empty, else sorted unique scopes.

        Raises:
            ConnectorReauthRequiredError: No refresh token, ``invalid_grant`` or HTTP 401.
            ConnectorTransportError: Timeout, network failure or 5xx (``refresh_transport_error``).
            ConnectorAuthError: Malformed HTTP 200 body (``malformed_refresh_response``) or other rejection.
        """
        refresh_token: Optional[str] = context.credential.refresh_token
        if not refresh_token:
            raise ConnectorReauthRequiredError("missing_refresh_token")
        provider_config: OAuthProviderConfigDAO = self._load_provider_config()
        form_values: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": provider_config.client_id,
        }
        if provider_config.client_secret:
            form_values["client_secret"] = provider_config.client_secret
        status, response_body = await self._post_form(
            url=provider_config.token_url,
            form_values=form_values,
            transport_error_code="refresh_transport_error",
        )
        self._ensure_refresh_accepted(status=status, response_body=response_body)
        return self._build_refresh_result(context=context, response_body=response_body)

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Revoke the refresh token (else access token); HTTP 200 and 400 ``invalid_token`` are success.

        Args:
            context (ConnectorExecutionContextDAO): Connection whose credential is revoked.

        Raises:
            ConnectorTransportError: ``revoke_failed`` on network errors, timeouts or other 4xx/5xx.
        """
        token: Optional[str] = context.credential.refresh_token or context.credential.access_token
        if not token:
            return None
        provider_config: OAuthProviderConfigDAO = self._load_provider_config()
        revoke_url: str = provider_config.revoke_url or "https://oauth2.googleapis.com/revoke"
        status, response_body = await self._post_form(
            url=revoke_url, form_values={"token": token}, transport_error_code="revoke_failed"
        )
        already_revoked: bool = (
            status == 400
            and isinstance(response_body, dict)
            and response_body.get("error") == "invalid_token"
        )
        if status == 200 or already_revoked:
            return None
        raise ConnectorTransportError("revoke_failed")

    async def close(self) -> None:
        """Idempotently close the owned HTTP session; a borrowed session is never closed."""
        owned_http_client: Optional[httpx.AsyncClient] = self._owned_http_client
        self._owned_http_client = None
        if owned_http_client is not None and not owned_http_client.is_closed:
            await owned_http_client.aclose()

    def _load_provider_config(self) -> OAuthProviderConfigDAO:
        """Load the Google profile at call time and apply configured test endpoint overrides."""
        provider_config: OAuthProviderConfigDAO = self._provider_registry.get_provider_config(
            provider_key=GOOGLE_PROVIDER_KEY
        )
        endpoint_overrides: dict[str, str] = {}
        if self._config.token_url_override is not None:
            endpoint_overrides["token_url"] = self._config.token_url_override
        if self._config.revoke_url_override is not None:
            endpoint_overrides["revoke_url"] = self._config.revoke_url_override
        return provider_config.model_copy(update=endpoint_overrides)

    @staticmethod
    def _build_union_scopes(*, requested_scopes: tuple[str, ...]) -> tuple[str, ...]:
        """Return the explicit full union with the OIDC identity scopes (never incremental auth)."""
        return tuple(sorted({GOOGLE_SCOPE_OPENID, GOOGLE_SCOPE_USERINFO_EMAIL, *requested_scopes}))

    @staticmethod
    def _build_login_hint(*, expected_account_label: Optional[str]) -> dict[str, str]:
        """Pin the consent screen to the already-connected account when upgrading scopes."""
        return {"login_hint": expected_account_label} if expected_account_label else {}

    async def _read_userinfo_object(self, *, access_token: str) -> dict[str, object]:
        """GET the UserInfo endpoint and return its JSON object or raise ``userinfo_failed``."""
        try:
            if isinstance(self._borrowed_http_client, aiohttp.ClientSession):
                async with self._borrowed_http_client.get(
                    url=self._config.userinfo_url,
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=aiohttp.ClientTimeout(total=self._config.timeout_seconds),
                    allow_redirects=False,
                ) as borrowed_response:
                    if borrowed_response.status != 200:
                        raise ConnectorAuthError("userinfo_failed")
                    raw: object = await borrowed_response.json(content_type=None)
                    if not isinstance(raw, dict):
                        raise ConnectorAuthError("userinfo_failed")
                    return raw
            response: httpx.Response = await self._http_client().get(
                url=self._config.userinfo_url,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=self._config.timeout_seconds,
                follow_redirects=False,
            )
            if response.status_code != 200:
                raise ConnectorAuthError("userinfo_failed")
            response_body: object = response.json()
        except (httpx.HTTPError, aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            raise ConnectorAuthError("userinfo_failed") from None
        if not isinstance(response_body, dict):
            raise ConnectorAuthError("userinfo_failed")
        return response_body

    async def _post_form(
        self, *, url: str, form_values: dict[str, str], transport_error_code: str
    ) -> tuple[int, object]:
        """Submit one form without redirects or retries; never expose response bodies in errors."""
        try:
            if isinstance(self._borrowed_http_client, aiohttp.ClientSession):
                async with self._borrowed_http_client.post(
                    url=url,
                    data=form_values,
                    timeout=aiohttp.ClientTimeout(total=self._config.timeout_seconds),
                    allow_redirects=False,
                ) as borrowed_response:
                    if borrowed_response.status >= 500:
                        raise ConnectorTransportError(transport_error_code)
                    return borrowed_response.status, self._parse_json_or_none(
                        text=await borrowed_response.text()
                    )
            response: httpx.Response = await self._http_client().post(
                url=url,
                data=form_values,
                timeout=self._config.timeout_seconds,
                follow_redirects=False,
            )
            if response.status_code >= 500:
                raise ConnectorTransportError(transport_error_code)
        except (httpx.HTTPError, aiohttp.ClientError, asyncio.TimeoutError):
            raise ConnectorTransportError(transport_error_code) from None
        return response.status_code, self._parse_json_or_none(text=response.text)

    @staticmethod
    def _parse_json_or_none(*, text: str) -> object:
        """Parse JSON text, returning ``None`` for malformed bodies."""
        try:
            return json.loads(text)
        except ValueError:
            return None

    @staticmethod
    def _ensure_refresh_accepted(*, status: int, response_body: object) -> None:
        """Map refresh rejections: invalid_grant/401 require reauth; other non-200 statuses are auth errors."""
        error_value: object = response_body.get("error") if isinstance(response_body, dict) else None
        if status == 401 or (status == 400 and error_value == "invalid_grant"):
            raise ConnectorReauthRequiredError("invalid_grant")
        if status != 200:
            raise ConnectorAuthError("refresh_rejected")

    @classmethod
    def _build_refresh_result(
        cls, *, context: ConnectorExecutionContextDAO, response_body: object
    ) -> RefreshResultDAO:
        """Validate an HTTP 200 refresh body into the next credential generation."""
        if not isinstance(response_body, dict):
            raise ConnectorAuthError("malformed_refresh_response")
        access_token: object = response_body.get("access_token")
        refresh_token: object = response_body.get("refresh_token")
        cls._register_provisional_secrets(values=(access_token, refresh_token))
        token_type: object = response_body.get("token_type") or "Bearer"
        if (
            not isinstance(access_token, str)
            or len(access_token) < _MIN_TOKEN_CHARS
            or (
                refresh_token is not None
                and (not isinstance(refresh_token, str) or len(refresh_token) < _MIN_TOKEN_CHARS)
            )
            or not isinstance(token_type, str)
        ):
            raise ConnectorAuthError("malformed_refresh_response")
        return RefreshResultDAO(
            credential=ProviderCredentialDAO(
                credential_version=context.credential.credential_version + 1,
                access_token=access_token,
                refresh_token=refresh_token or context.credential.refresh_token,
                token_type=token_type,
            ),
            expires_at=cls._parse_expires_at(
                expires_in=response_body.get("expires_in", None), present="expires_in" in response_body
            ),
            granted_scopes=cls._parse_granted_scopes(
                scope=response_body.get("scope"), present="scope" in response_body
            ),
        )

    @staticmethod
    def _parse_expires_at(*, expires_in: object, present: bool) -> Optional[datetime]:
        """Return ``now + expires_in`` for a positive integer, ``None`` when absent, else reject."""
        if not present:
            return None
        if isinstance(expires_in, bool) or not isinstance(expires_in, int) or expires_in <= 0:
            raise ConnectorAuthError("malformed_refresh_response")
        try:
            return datetime.now(timezone.utc) + timedelta(seconds=expires_in)
        except OverflowError:
            raise ConnectorAuthError("malformed_refresh_response") from None

    @staticmethod
    def _parse_granted_scopes(*, scope: object, present: bool) -> Optional[tuple[str, ...]]:
        """Return ``None`` when omitted (preserve grants), ``()`` when blank, else sorted unique scopes."""
        if not present:
            return None
        if not isinstance(scope, str):
            raise ConnectorAuthError("malformed_refresh_response")
        return tuple(sorted(set(scope.split())))

    @staticmethod
    def _register_provisional_secrets(*, values: tuple[object, ...]) -> None:
        """Register returned tokens with the operation redactor before any validation can echo them."""
        redactor: Optional[SecretRedactor] = SecretRedactor.active()
        if redactor is None:
            return
        for value in values:
            if isinstance(value, str) and value:
                redactor.register_secret(value=value)

    def _http_client(self) -> httpx.AsyncClient:
        """Return the borrowed client or lazily create an owned client without automatic retries."""
        if isinstance(self._borrowed_http_client, httpx.AsyncClient):
            return self._borrowed_http_client
        if self._owned_http_client is None:
            self._owned_http_client = httpx.AsyncClient(timeout=self._config.timeout_seconds)
        return self._owned_http_client
