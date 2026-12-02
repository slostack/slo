"""Exercise the shared helper's borrowed real OAuth flow against local Google HTTP."""

from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer

from src.auth.browser_host import BrowserHost
from src.connectors.adapters.google_auth import GoogleAuthClientConfigDAO, GoogleAuthHelper
from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from src.connectors.auth.oauth import ConnectorOAuthFlow
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.locks import ConnectorLockManager
from src.connectors.dao import ConnectRequestDAO
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from tests.connectors._fakes import StubIdentityProvider
from tests.connectors.test_connector_service import LoopbackServiceCallbacks
from tests.connectors.test_gmail_journey import LocalGmailRegistry, LocalGoogleProviderRegistry


async def test_injected_oauth_flow_connects_and_persists_verified_google_identity(tmp_path: Path) -> None:
    """Use the borrowed strict flow rather than silently constructing a different attempt."""

    async def userinfo(request: web.Request) -> web.Response:
        """Return the locally verified Google identity."""
        return web.json_response({"sub": "google-sub", "email": "user@example.com", "email_verified": True})

    application = web.Application()
    application.router.add_get("/userinfo", userinfo)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        registry = LocalGoogleProviderRegistry(base_url=provider.base_url)
        flow = ConnectorOAuthFlow(
            provider_config=registry.get_provider_config(provider_key="google"),
            browser_host=BrowserHost(environment={}, platform="linux"),
        )
        helper = GoogleAuthHelper(
            oauth_flow=flow,
            provider_registry=registry,
            config=GoogleAuthClientConfigDAO(userinfo_url=str(server.make_url("/userinfo"))),
        )
        adapter = GmailConnectorAdapter(google_auth=helper)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        locks = ConnectorLockManager(locks_dir=tmp_path / "connectors" / "locks")
        service = ConnectorService(
            repository=repository,
            registry=LocalGmailRegistry(adapter=adapter),
            lock_manager=locks,
            refresher=ConnectorTokenRefresher(repository=repository, lock_manager=locks),
        )
        try:
            await service.connect(
                request=ConnectRequestDAO(connector_id="gmail"), callbacks=LoopbackServiceCallbacks()
            )
            connection, credential, bindings = await repository.find_by_provider_full(provider_key="google")
            assert connection is not None and connection.account_subject == "google-sub"
            assert credential is not None and credential.credential_version == 1
            assert [binding.connector_id for binding in bindings] == ["gmail"]
        finally:
            await service.close()
            await adapter.close()
            await helper.close()
