"""Google consent publication through real OAuth, local HTTP and isolated SQLite."""

from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.auth.browser_host import BrowserHost
from src.connectors.adapters.google_auth import GoogleAuthClientConfigDAO, GoogleAuthHelper
from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
from src.connectors.adapters.google_drive_docs.dao import SCOPE_DRIVE_READONLY
from src.connectors.dao import ConnectRequestDAO, ProviderConnectionDAO, ProviderCredentialDAO
from src.connectors.errors import ConnectorAuthError, ConnectorStaleAuthorizationError
from src.connectors.repository import ConnectorMetadataRepository
from tests.connectors._fakes import StubIdentityProvider
from tests.connectors.adapters.google_drive_docs._stub_google import build_service
from tests.connectors.test_gmail_journey import LocalGoogleProviderRegistry
from tests.connectors.test_gmail_lifecycle import RecordingGoogleCallbacks
from tests.connectors.test_google_auth import build_google_context


@pytest.mark.parametrize("force_reauth", [False, True])
@pytest.mark.parametrize("outcome", ["reduced", "empty", "wrong_subject", "security_race", "credential_race"])
async def test_google_consent_publishes_actual_grants_only_for_current_identity_and_generation(
    *, tmp_path: Path, force_reauth: bool, outcome: str
) -> None:
    """Request the full union, retain declined siblings, and reject stale or wrong-account consent."""
    repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
    assert repository.connectors_dir.resolve().is_relative_to(tmp_path.resolve())
    await repository.open()
    seeded = build_google_context()
    gmail_scope: str = "https://www.googleapis.com/auth/gmail.readonly"
    connection: ProviderConnectionDAO = seeded.connection.model_copy(
        update={"granted_scopes": (gmail_scope,)}
    )
    credential: ProviderCredentialDAO = seeded.credential
    await repository.commit_connection_atomic(
        connection=connection,
        credential=credential,
        binding=seeded.binding,
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    calls: list[str] = []
    returned_scopes: str = "" if outcome == "empty" else SCOPE_DRIVE_READONLY

    async def token(request: web.Request) -> web.Response:
        """Return a granular grant with no replacement refresh token."""
        calls.append(request.path)
        return web.json_response(
            {"access_token": "new-consent-token", "expires_in": 3600, "scope": returned_scopes}
        )

    async def userinfo(request: web.Request) -> web.Response:
        """Return verified identity, optionally after a competing committed generation."""
        nonlocal connection, credential
        calls.append(request.path)
        if outcome in {"security_race", "credential_race"}:
            next_connection = connection.model_copy(
                update={
                    "security_version": connection.security_version + int(outcome == "security_race"),
                    "credential_version": connection.credential_version + int(outcome == "credential_race"),
                }
            )
            next_credential = credential.model_copy(
                update={
                    "credential_version": next_connection.credential_version,
                    "refresh_token": "concurrent-refresh-token",
                }
            )
            await repository.commit_connection_atomic(
                connection=next_connection,
                credential=next_credential,
                binding=seeded.binding,
                expected_connection_id=connection.connection_id,
                expected_security_version=connection.security_version,
                expected_credential_version=connection.credential_version,
            )
            connection, credential = next_connection, next_credential
        return web.json_response(
            {
                "sub": "wrong-subject" if outcome == "wrong_subject" else connection.account_subject,
                "email": "updated@example.com",
                "email_verified": True,
            }
        )

    application = web.Application()
    application.router.add_post("/token", token)
    application.router.add_get("/userinfo", userinfo)
    async with TestServer(application) as server, StubIdentityProvider() as provider:
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=provider.base_url),
            config=GoogleAuthClientConfigDAO(
                userinfo_url=str(server.make_url("/userinfo")),
                token_url_override=str(server.make_url("/token")),
            ),
            browser_host=BrowserHost(environment={}, platform="linux"),
        )
        adapter = GoogleDriveDocsConnectorAdapter(google_auth_helper=helper)
        service = build_service(repository=repository, adapter=adapter)
        callbacks = RecordingGoogleCallbacks()
        request = ConnectRequestDAO(connector_id="google_drive_docs", force_reauth=force_reauth)
        try:
            if outcome == "wrong_subject":
                with pytest.raises(ConnectorAuthError, match="account_identity_mismatch"):
                    await service.connect(request=request, callbacks=callbacks)
            elif outcome in {"security_race", "credential_race"}:
                with pytest.raises(ConnectorStaleAuthorizationError, match="connection_changed_during_auth"):
                    await service.connect(request=request, callbacks=callbacks)
            else:
                await service.connect(request=request, callbacks=callbacks)
            assert calls == ["/token", "/userinfo"]
            assert len(callbacks.consents) == 1
            consent: dict[str, list[str]] = callbacks.consents[0]
            assert set(consent["scope"][0].split()) == {
                gmail_scope,
                "https://www.googleapis.com/auth/drive",
                "https://www.googleapis.com/auth/documents",
                "openid",
                "https://www.googleapis.com/auth/userinfo.email",
            }
            assert "include_granted_scopes" not in consent
            assert consent["login_hint"] == [seeded.connection.account_label]
            stored_connection, stored_credential, bindings = await repository.find_by_provider_full(
                provider_key="google"
            )
            if outcome not in {"reduced", "empty"}:
                assert (stored_connection, stored_credential, bindings) == (
                    connection,
                    credential,
                    (seeded.binding,),
                )
                return
            assert stored_connection is not None and stored_credential is not None
            assert stored_connection.connection_id == connection.connection_id
            assert stored_connection.account_subject == connection.account_subject
            assert stored_connection.account_label == "updated@example.com"
            assert stored_connection.granted_scopes == tuple(returned_scopes.split())
            assert stored_connection.security_version == connection.security_version + 1
            assert stored_connection.credential_version == connection.credential_version + 1
            assert stored_credential.credential_version == stored_connection.credential_version
            assert stored_credential.access_token == "new-consent-token"
            assert stored_credential.refresh_token == credential.refresh_token
            assert {binding.connector_id for binding in bindings} == {"gmail", "google_drive_docs"}
            assert next(binding for binding in bindings if binding.connector_id == "gmail") == seeded.binding
            assert (
                next(
                    binding for binding in bindings if binding.connector_id == "google_drive_docs"
                ).adapter_ref
                is None
            )
        finally:
            await service.close()
            await adapter.close()
            await helper.close()
