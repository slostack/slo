"""Gmail foundation lifecycle and adapter journeys using real SQLite and local Google HTTP."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
from typing import Optional

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.auth.browser_host import BrowserHost
from src.connectors.adapters.google_auth import GoogleAuthClientConfigDAO, GoogleAuthHelper
from src.connectors.auth.providers import OAuthProviderRegistry
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.dao import (
    AdapterPreparedActionDAO,
    ConnectRequestDAO,
    OAuthProviderConfigDAO,
    PreparedActionDAO,
    canonical_json_bytes,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import ConnectorAdapter
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from tests.connectors._fakes import StubIdentityProvider
from tests.connectors.test_connector_service import LoopbackServiceCallbacks
from tests.connectors.test_google_auth import build_google_context


class LocalGoogleProviderRegistry(OAuthProviderRegistry):
    """Supply the controlled OAuth endpoints through the public profile seam."""

    def __init__(self, *, base_url: str) -> None:
        """Capture the local IdP address."""
        self.base_url: str = base_url

    def get_provider_config(self, *, provider_key: str) -> OAuthProviderConfigDAO:
        """Return Google installed-app consent parameters with local HTTP endpoints."""
        return OAuthProviderConfigDAO(
            provider_key="google",
            client_id="synthetic-client",
            authorize_url=f"{self.base_url}/authorize",
            token_url=f"{self.base_url}/token",
            revoke_url=f"{self.base_url}/revoke",
            extra_authorize_params={"access_type": "offline", "prompt": "consent"},
        )


class LocalGmailRegistry(ConnectorRegistry):
    """Keep production descriptors while injecting the local Google adapter factory."""

    def __init__(self, *, adapter: ConnectorAdapter) -> None:
        """Borrow the real Gmail adapter with local HTTP collaborators."""
        self.adapter: ConnectorAdapter = adapter

    def resolve(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str] = None,
        config: Optional[Mapping[str, object]] = None,
    ) -> ConnectorAdapter:
        """Use the local Gmail adapter only; retain custom registry semantics otherwise."""
        if connector_id == "gmail":
            assert adapter_ref is None
            return self.adapter
        return super().resolve(connector_id=connector_id, adapter_ref=adapter_ref, config=config)


async def test_connect_gmail_strict_oauth_oidc_sub_and_fail_closed_guards(tmp_path: Path) -> None:
    """Connect a built-in without --adapter and read the verified identity and credentials back."""
    from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter

    async def userinfo(request: web.Request) -> web.Response:
        """Return verified OIDC identity, including irrelevant benign claims."""
        return web.json_response(
            {"sub": "stable-google-sub", "email": "user@example.com", "email_verified": True, "name": "User"}
        )

    application = web.Application()
    application.router.add_get("/userinfo", userinfo)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=provider.base_url),
            config=GoogleAuthClientConfigDAO(userinfo_url=str(server.make_url("/userinfo"))),
            browser_host=BrowserHost(environment={}, platform="linux"),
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
            status = await service.connect(
                request=ConnectRequestDAO(connector_id="gmail"), callbacks=LoopbackServiceCallbacks()
            )
            assert status.status == "connected"
            connection, credential, bindings = await repository.find_by_provider_full(provider_key="google")
            assert connection is not None and credential is not None
            assert connection.account_subject == "stable-google-sub"
            assert connection.account_label == "user@example.com"
            assert bindings[0].adapter_ref is None
            assert len(bindings[0].cached_actions) == 6
            assert credential.credential_version == 1
            assert repository.db_path.stat().st_mode & 0o777 == 0o600
        finally:
            await service.close()
            await adapter.close()
            await helper.close()


def finalize_prepared(prepared: AdapterPreparedActionDAO) -> PreparedActionDAO:
    """Construct the foundation immutable dispatch value without implementing permissions."""
    values = prepared.model_dump()
    digest = hashlib.sha256(
        canonical_json_bytes(
            value=(
                prepared.connector_id,
                prepared.action_id,
                prepared.canonical_arguments_json,
                prepared.wire_plan_json,
                prepared.wire_plan_steps,
                prepared.confirmation_preview,
            )
        )
    ).hexdigest()
    return PreparedActionDAO(**values, authorization_fingerprint="a" * 64, payload_sha256=digest)


async def test_gmail_frozen_send_and_prepared_guards() -> None:
    """Prepare once without HTTP, then transmit exactly the frozen MIME bytes once."""
    from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
    from src.connectors.errors import ConnectorConfigError

    submissions: list[dict[str, object]] = []

    async def send(request: web.Request) -> web.Response:
        """Record bytes received by Google's controlled send boundary."""
        submissions.append(await request.json())
        return web.json_response({"id": "sent", "threadId": "thread"})

    application = web.Application()
    application.router.add_post("/gmail/v1/users/me/messages/send", send)
    async with TestServer(application) as server:
        adapter = GmailConnectorAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        context = build_google_context()
        arguments = {"to": ["other@example.com"], "subject": "Topic", "body": "Hello\r\nworld"}
        try:
            assert len(adapter.actions()) == 6
            with pytest.raises(ConnectorConfigError):
                await adapter.execute(context=context, action_id="gmail_send_message", arguments=arguments)
            prepared = await adapter.prepare_action(
                context=context, action_id="gmail_send_message", arguments=arguments
            )
            assert submissions == []
            assert prepared.confirmation_preview.content_sections[0].content == "Hello\nworld"
            frozen = finalize_prepared(prepared)
            result = await adapter.execute(
                context=context, action_id="gmail_send_message", prepared_action=frozen
            )
            assert result.data["message_id"] == "sent"
            assert submissions == [{"raw": json.loads(prepared.wire_plan_json)["raw_b64url"]}]
            with pytest.raises(ConnectorConfigError):
                await adapter.execute(context=context, action_id="gmail_create_draft", prepared_action=frozen)
            assert len(submissions) == 1
        finally:
            await adapter.close()
