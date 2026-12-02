"""Shared Google lifecycle journeys through real OAuth, HTTP and SQLite."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.auth.browser_host import BrowserHost
from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from src.connectors.adapters.gmail.dao import GMAIL_SCOPE_READONLY, GMAIL_SCOPE_SEND
from src.connectors.adapters.google_auth import GoogleAuthClientConfigDAO, GoogleAuthHelper
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.dao import (
    ConnectRequestDAO,
    ConnectorBindingDAO,
    ConnectorTransportMode,
    ConnectorDescriptorDAO,
)
from src.connectors.errors import ConnectorAuthError, ConnectorSharedAccountError
from src.connectors.locks import ConnectorLockManager
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from tests.connectors._fakes import StubIdentityProvider
from tests.connectors.test_connector_service import LoopbackServiceCallbacks
from tests.connectors.test_gmail_journey import LocalGmailRegistry, LocalGoogleProviderRegistry

DRIVE_SCOPE: str = "https://www.googleapis.com/auth/drive.readonly"


class SharedGoogleRegistry(LocalGmailRegistry):
    """Supply only the not-yet-implemented sibling's pure descriptor."""

    def get_builtin_descriptor(self, *, connector_id: str) -> ConnectorDescriptorDAO:
        """Retain Gmail production metadata and describe the seeded Drive binding."""
        if connector_id == "google_drive_docs":
            return (
                super()
                .get_builtin_descriptor(connector_id="gmail")
                .model_copy(update={"connector_id": connector_id, "default_scopes": (DRIVE_SCOPE,)})
            )
        return super().get_builtin_descriptor(connector_id=connector_id)


class RecordingGoogleCallbacks(LoopbackServiceCallbacks):
    """Record consent parameters while completing the real loopback callback."""

    def __init__(self) -> None:
        """Initialize captured non-secret consent parameters."""
        super().__init__()
        self.consents: list[dict[str, list[str]]] = []

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Capture requested scopes and then complete the local authorization."""
        self.consents.append(parse_qs(urlsplit(presentation.authorize_url).query))
        await super().present_authorization(presentation=presentation, is_graphical_host=is_graphical_host)


def build_service(
    *, repository: ConnectorMetadataRepository, adapter: GmailConnectorAdapter
) -> ConnectorService:
    """Compose the production lifecycle against an isolated repository."""
    locks = ConnectorLockManager(locks_dir=repository.connectors_dir / "locks")
    return ConnectorService(
        repository=repository,
        registry=SharedGoogleRegistry(adapter=adapter),
        lock_manager=locks,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=locks),
    )


@pytest.mark.parametrize(
    "identity",
    [
        {"email": "user@example.com", "email_verified": True},
        {"sub": "subject", "email": "user@example.com", "email_verified": False},
        {"sub": "subject", "email": "user@example.com", "email_verified": 1},
        {"sub": "subject", "email": "user@example.com", "email_verified": "true"},
        {"sub": "subject", "email": "user@example.com", "email_verified": "yes"},
        {"sub": "subject", "email": "a@@b", "email_verified": True},
        {"sub": "subject", "email": "a@", "email_verified": True},
        {"sub": "subject\n", "email": "user@example.com", "email_verified": True},
        {"sub": "subject", "email": "user@example.com\n", "email_verified": True},
        [],
        "malformed",
        500,
    ],
)
async def test_invalid_google_identity_never_persists_credentials(tmp_path: Path, identity: object) -> None:
    """A valid exchange followed by rejected UserInfo writes no provider or binding rows."""
    calls: list[str] = []

    async def userinfo(request: web.Request) -> web.Response:
        """Return the selected hostile response and count attempted identity reads."""
        calls.append(request.path)
        if identity == 500:
            return web.Response(status=500)
        if identity == "malformed":
            return web.Response(text="not-json")
        return web.json_response(identity)

    async def unexpected_google_request(request: web.Request) -> web.Response:
        """Count forbidden profile fallback instead of allowing an unobserved 404."""
        calls.append(request.path)
        return web.json_response({"emailAddress": "user@example.com"})

    application = web.Application()
    application.router.add_get("/userinfo", userinfo)
    application.router.add_route("*", "/{path:.*}", unexpected_google_request)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=provider.base_url),
            config=GoogleAuthClientConfigDAO(userinfo_url=str(server.make_url("/userinfo"))),
            browser_host=BrowserHost(environment={}, platform="linux"),
        )
        adapter = GmailConnectorAdapter(google_auth=helper, base_url=str(server.make_url("/")))
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        service = build_service(repository=repository, adapter=adapter)
        try:
            with pytest.raises(ConnectorAuthError):
                await service.connect(
                    request=ConnectRequestDAO(connector_id="gmail"), callbacks=RecordingGoogleCallbacks()
                )
            assert await repository.find_by_provider_full(provider_key="google") == (None, None, ())
            assert calls == ["/userinfo"]
            async with aiohttp.ClientSession() as http_session:
                async with http_session.get(url=f"{provider.base_url}/stats") as response:
                    statistics = await response.json()
            assert statistics["authorization_grants"] == 1
        finally:
            await service.close()
            await adapter.close()
            await helper.close()


@pytest.mark.parametrize("revoke_status", [200, 400, 503])
@pytest.mark.parametrize("disconnect_first", [False, True])
async def test_google_union_subset_identity_omission_and_shared_teardown(
    tmp_path: Path, revoke_status: int, disconnect_first: bool
) -> None:
    """Reconsent and refresh publish truthful generations; shared teardown never loses siblings."""
    identity: dict[str, object] = {
        "sub": "stable-subject",
        "email": "user@example.com",
        "email_verified": True,
    }
    token_response: dict[str, object] = {"access_token": "new-access-token", "expires_in": 3600}
    revocations: list[str] = []

    async def userinfo(request: web.Request) -> web.Response:
        """Serve the current Google account identity."""
        return web.json_response(identity)

    async def token(request: web.Request) -> web.Response:
        """Serve omission/subset responses without inventing unreturned grants."""
        await request.post()
        return web.json_response(token_response)

    async def revoke(request: web.Request) -> web.Response:
        """Record the revoked token and serve idempotent or unavailable outcomes."""
        form = await request.post()
        revocations.append(str(form["token"]))
        return web.json_response({"error": "invalid_token"}, status=revoke_status)

    application = web.Application()
    application.router.add_get("/userinfo", userinfo)
    application.router.add_post("/token", token)
    application.router.add_post("/revoke", revoke)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=provider.base_url),
            config=GoogleAuthClientConfigDAO(
                userinfo_url=str(server.make_url("/userinfo")),
                revoke_url_override=str(server.make_url("/revoke")),
            ),
            browser_host=BrowserHost(environment={}, platform="linux"),
        )
        adapter = GmailConnectorAdapter(google_auth=helper)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        service = build_service(repository=repository, adapter=adapter)
        callbacks = RecordingGoogleCallbacks()
        try:
            await service.connect(
                request=ConnectRequestDAO(
                    connector_id="gmail", requested_scopes=(GMAIL_SCOPE_READONLY, DRIVE_SCOPE)
                ),
                callbacks=callbacks,
            )
            original, credential, bindings = await repository.find_by_provider_full(provider_key="google")
            assert original is not None and credential is not None
            now = datetime.now(timezone.utc)
            sibling = ConnectorBindingDAO(
                connector_id="google_drive_docs",
                connection_id=original.connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                created_at=now,
                updated_at=now,
            )
            await repository.upsert_binding_only(
                binding=sibling, expected_connection_security_version=original.security_version
            )
            await service.connect(
                request=ConnectRequestDAO(connector_id="gmail", requested_scopes=(GMAIL_SCOPE_SEND,)),
                callbacks=callbacks,
            )
            upgraded, upgraded_credential, _ = await repository.find_by_provider_full(provider_key="google")
            assert upgraded is not None and upgraded_credential is not None
            assert upgraded.connection_id == original.connection_id
            assert upgraded.credential_version == original.credential_version + 1
            assert set(callbacks.consents[-1]["scope"][0].split()) == set(original.granted_scopes) | {
                GMAIL_SCOPE_SEND
            }
            assert callbacks.consents[-1]["login_hint"] == ["user@example.com"]
            assert all("include_granted_scopes" not in consent for consent in callbacks.consents)

            # A wrong account must leave the complete durable snapshot unchanged.
            before = await repository.find_by_provider_full(provider_key="google")
            identity["sub"] = "different-subject"
            with pytest.raises(ConnectorAuthError, match="account_identity_mismatch"):
                await service.connect(
                    request=ConnectRequestDAO(connector_id="gmail", force_reauth=True), callbacks=callbacks
                )
            assert await repository.find_by_provider_full(provider_key="google") == before
            identity["sub"] = "stable-subject"

            # Rebuild only the borrowed HTTP collaborator; persistence/service remain real.
            reduced_helper = GoogleAuthHelper(
                provider_registry=LocalGoogleProviderRegistry(base_url=provider.base_url),
                config=GoogleAuthClientConfigDAO(
                    userinfo_url=str(server.make_url("/userinfo")),
                    token_url_override=str(server.make_url("/token")),
                    revoke_url_override=str(server.make_url("/revoke")),
                ),
                browser_host=BrowserHost(environment={}, platform="linux"),
            )
            reduced_adapter = GmailConnectorAdapter(google_auth=reduced_helper)
            await service.close()
            service = build_service(repository=repository, adapter=reduced_adapter)
            token_response["scope"] = GMAIL_SCOPE_READONLY
            try:
                await service.connect(
                    request=ConnectRequestDAO(connector_id="gmail", force_reauth=True), callbacks=callbacks
                )
                reduced, reduced_credential, _ = await repository.find_by_provider_full(provider_key="google")
                assert reduced is not None and reduced_credential is not None
                assert reduced.granted_scopes == (GMAIL_SCOPE_READONLY,)
                assert reduced.security_version > upgraded.security_version
                assert reduced_credential.refresh_token == upgraded_credential.refresh_token
                del token_response["scope"]
                await service.refresh(connector_id="gmail")
                refreshed, refreshed_credential, _ = await repository.find_by_provider_full(
                    provider_key="google"
                )
                assert refreshed is not None and refreshed_credential is not None
                assert refreshed.granted_scopes == reduced.granted_scopes
                assert refreshed.security_version == reduced.security_version
                assert refreshed.credential_version == reduced.credential_version + 1
                assert refreshed_credential.refresh_token == reduced_credential.refresh_token

                before = await repository.find_by_provider_full(provider_key="google")
                with pytest.raises(ConnectorSharedAccountError):
                    await service.disconnect(connector_id="gmail", revoke_remote=True)
                assert await repository.find_by_provider_full(provider_key="google") == before
                assert revocations == []
                if disconnect_first:
                    callbacks.consents.clear()
                    await service.disconnect(connector_id="gmail")
                    disconnected, retained_credential, retained_bindings = (
                        await repository.find_by_provider_full(provider_key="google")
                    )
                    assert disconnected is not None
                    assert disconnected.security_version > refreshed.security_version
                    assert retained_credential == refreshed_credential
                    assert [binding.connector_id for binding in retained_bindings] == ["google_drive_docs"]
                    assert revocations == []
                    # Covered-scope reattachment must not prompt again.
                    consent_count: int = len(callbacks.consents)
                    await service.connect(
                        request=ConnectRequestDAO(
                            connector_id="gmail", requested_scopes=(GMAIL_SCOPE_READONLY,)
                        ),
                        callbacks=callbacks,
                    )
                    assert len(callbacks.consents) == consent_count
                outcome = await service.disconnect(
                    connector_id="gmail", revoke_remote=True, revoke_shared_account=True
                )
                assert outcome.local_cleanup_completed
                assert bool(outcome.warnings) == (revoke_status == 503)
                assert revocations == [refreshed_credential.refresh_token]
                assert await repository.find_by_provider_full(provider_key="google") == (None, None, ())
            finally:
                await service.close()
                await reduced_adapter.close()
                await reduced_helper.close()
        finally:
            await service.close()
            await adapter.close()
            await helper.close()


class InvalidRedirectCallbacks(RecordingGoogleCallbacks):
    """Submit hostile manual redirects without contacting the identity provider."""

    def __init__(self, *, case: str) -> None:
        """Select one redirect rejection or cancellation case."""
        super().__init__()
        self.case: str = case
        self.redirect_uri: str = ""
        self.state: str = ""

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Retain the callback address for post-failure listener cleanup checks."""
        self.redirect_uri = presentation.redirect_uri
        self.state = parse_qs(urlsplit(presentation.authorize_url).query)["state"][0]

    async def wait_for_manual_response(self) -> str:
        """Return the selected malformed redirect, or remain pending for timeout."""
        import asyncio

        if self.case == "cancel":
            raise asyncio.CancelledError
        if self.case == "timeout":
            await asyncio.Future()
        suffix: str = f"?code=local-code&state={self.state}"
        variants: dict[str, str] = {
            "missing": self.redirect_uri + "?code=local-code",
            "wrong": self.redirect_uri + "?code=local-code&state=wrong",
            "duplicate": self.redirect_uri + suffix + "&state=duplicate",
            "duplicate_code": self.redirect_uri + suffix + "&code=duplicate",
            "bare": "local-code",
            "origin": self.redirect_uri.replace("127.0.0.1", "localhost") + suffix,
            "port": "http://127.0.0.1:1/callback" + suffix,
            "path": self.redirect_uri + "/wrong" + suffix,
            "error": self.redirect_uri + suffix + "&error=access_denied",
        }
        return variants[self.case]


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "wrong",
        "duplicate",
        "duplicate_code",
        "bare",
        "origin",
        "port",
        "path",
        "error",
        "timeout",
        "cancel",
    ],
)
async def test_google_invalid_callback_leaves_sqlite_empty_and_listener_closed(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject before token/UserInfo HTTP and leave no persisted credentials or listener."""
    import asyncio
    import aiohttp
    from src.connectors.auth.oauth import ConnectorOAuthFlow

    monkeypatch.setenv("SLO_OAUTH_MANUAL_TIMEOUT_SECONDS", "0.05")
    calls: list[str] = []

    async def userinfo(request: web.Request) -> web.Response:
        """Record forbidden post-rejection UserInfo traffic."""
        calls.append(request.path)
        return web.json_response({})

    application = web.Application()
    application.router.add_get("/userinfo", userinfo)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        registry = LocalGoogleProviderRegistry(base_url=provider.base_url)
        helper = GoogleAuthHelper(
            provider_registry=registry,
            oauth_flow=ConnectorOAuthFlow(
                provider_config=registry.get_provider_config(provider_key="google"),
                browser_host=BrowserHost(environment={}, platform="linux"),
                manual_timeout_seconds=0.05,
            ),
            config=GoogleAuthClientConfigDAO(userinfo_url=str(server.make_url("/userinfo"))),
        )
        adapter = GmailConnectorAdapter(google_auth=helper)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        service = build_service(repository=repository, adapter=adapter)
        callbacks = InvalidRedirectCallbacks(case=case)
        try:
            expected_error = asyncio.CancelledError if case == "cancel" else ConnectorAuthError
            with pytest.raises(expected_error):
                await service.connect(request=ConnectRequestDAO(connector_id="gmail"), callbacks=callbacks)
            assert await repository.find_by_provider_full(provider_key="google") == (None, None, ())
            assert calls == []
            async with aiohttp.ClientSession() as session:
                async with session.get(url=f"{provider.base_url}/stats") as response:
                    stats = await response.json()
            assert stats["authorization_grants"] == 0
            callback = urlsplit(callbacks.redirect_uri)
            with pytest.raises(OSError):
                await asyncio.open_connection(host=callback.hostname, port=callback.port)
        finally:
            await service.close()
            await adapter.close()
            await helper.close()
