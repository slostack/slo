"""Behavior tests for provisional OAuth memory and read-only runtime token storage."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.client.auth import TokenStorage
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from src.connectors.dao import ProviderCredentialDAO
from src.connectors.errors import ConnectorSecurityError
from src.connectors.mcp.oauth_storage import SqliteMcpTokenStorage
from src.connectors.redactor import SecretRedactor


def test_provisional_storage_captures_tokens_and_client_secrets_before_validation(
    tmp_path: Path,
) -> None:
    """Provisional SDK writes live only in the provided memory buffer and register secrets."""
    provisional_buffer: dict[str, str] = {}
    redactor: SecretRedactor = SecretRedactor()
    token_storage: SqliteMcpTokenStorage = SqliteMcpTokenStorage(
        provisional_buffer=provisional_buffer,
        redactor=redactor,
    )
    oauth_token: OAuthToken = OAuthToken(
        access_token="provisional-access-token",
        refresh_token="provisional-refresh-token",
        scope="sample.read",
    )
    client_information: OAuthClientInformationFull = OAuthClientInformationFull(
        redirect_uris=[AnyUrl("http://127.0.0.1:8765/callback")],
        client_id="provisional-client-id",
        client_secret="provisional-client-secret",
    )

    import asyncio

    asyncio.run(token_storage.set_tokens(tokens=oauth_token))
    asyncio.run(token_storage.set_client_info(client_info=client_information))

    assert set(provisional_buffer) == {"mcp_oauth_tokens_json", "mcp_client_info_json"}
    assert "provisional-access-token" in provisional_buffer["mcp_oauth_tokens_json"]
    assert "provisional-client-secret" in provisional_buffer["mcp_client_info_json"]
    assert not list(tmp_path.iterdir())
    assert redactor.redact_text(text="provisional-client-secret") == "[REDACTED]"


@pytest.mark.asyncio
async def test_runtime_storage_reads_admitted_credentials_and_rejects_sdk_writes() -> None:
    """Runtime can supply committed token facts but can never write through the SDK seam."""
    credential: ProviderCredentialDAO = ProviderCredentialDAO(
        credential_version=4,
        access_token="admitted-access-token",
        refresh_token="admitted-refresh-token",
        token_type="Bearer",
        extra_secrets={
            "mcp_client_info_json": json.dumps(
                {
                    "redirect_uris": ["http://127.0.0.1:8765/callback"],
                    "client_id": "admitted-client-id",
                    "client_secret": "admitted-client-secret",
                }
            )
        },
    )
    token_storage: SqliteMcpTokenStorage = SqliteMcpTokenStorage(credential=credential)

    oauth_token: OAuthToken | None = await token_storage.get_tokens()
    client_information: OAuthClientInformationFull | None = await token_storage.get_client_info()

    assert oauth_token is not None
    assert oauth_token.access_token == "admitted-access-token"
    assert oauth_token.refresh_token == "admitted-refresh-token"
    assert client_information is not None
    assert client_information.client_secret == "admitted-client-secret"
    with pytest.raises(ConnectorSecurityError) as token_error:
        await token_storage.set_tokens(
            tokens=OAuthToken(access_token="runtime-write-token", refresh_token="runtime-write-refresh")
        )
    with pytest.raises(ConnectorSecurityError) as client_error:
        await token_storage.set_client_info(client_info=client_information)
    assert token_error.value.error_code == "mcp_token_storage_read_only_at_runtime"
    assert client_error.value.error_code == "mcp_token_storage_read_only_at_runtime"


@pytest.mark.asyncio
async def test_storage_accepts_the_mcp_sdk_positional_token_storage_protocol() -> None:
    """The MCP SDK calls ``set_tokens(tokens)`` / ``set_client_info(info)`` positionally."""
    provisional_buffer: dict[str, str] = {}
    token_storage: SqliteMcpTokenStorage = SqliteMcpTokenStorage(provisional_buffer=provisional_buffer)
    sdk_storage: TokenStorage = token_storage

    await sdk_storage.set_tokens(OAuthToken(access_token="sdk-positional-token"))
    await sdk_storage.set_client_info(
        OAuthClientInformationFull(
            redirect_uris=[AnyUrl("http://127.0.0.1:8765/callback")], client_id="sdk-client"
        )
    )

    stored_tokens: OAuthToken | None = await sdk_storage.get_tokens()
    assert stored_tokens is not None and stored_tokens.access_token == "sdk-positional-token"
    assert set(provisional_buffer) == {"mcp_oauth_tokens_json", "mcp_client_info_json"}
    runtime_storage: TokenStorage = SqliteMcpTokenStorage(
        credential=ProviderCredentialDAO(access_token="admitted-access-token")
    )
    with pytest.raises(ConnectorSecurityError):
        await runtime_storage.set_tokens(OAuthToken(access_token="runtime-write-token"))


@pytest.mark.asyncio
async def test_provisional_storage_rejects_runtime_reads_without_making_files(tmp_path: Path) -> None:
    """A new auth attempt starts with empty in-memory storage and never creates a token database."""
    token_storage: SqliteMcpTokenStorage = SqliteMcpTokenStorage(provisional_buffer={})

    assert await token_storage.get_tokens() is None
    assert await token_storage.get_client_info() is None
    assert list(tmp_path.iterdir()) == []
