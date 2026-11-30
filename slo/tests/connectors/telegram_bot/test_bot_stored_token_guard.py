"""Stored Bot API token guard journeys through the real service, refresher and SQLite repository."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from src.connectors.adapters.telegram_bot.adapter import (
    CONNECTOR_ID,
    PROVIDER_KEY,
    READ_ACTION,
    TelegramBotConnectorAdapter,
)
from src.connectors.dao import (
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
)
from src.connectors.errors import ConnectorAuthError, ConnectorConfigError, ConnectorError
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService
from tests.connectors.telegram_bot._bot_service import (
    SyntheticTelegramBotAPI,
    build_bot_connector_service,
    build_synthetic_bot_http_transport,
    find_bot_execution_context,
)

_MALFORMED_STORED_TOKEN: str = "stored-token-without-botfather-shape"


async def _seed_bot_connection(*, connectors_dir: Path, credential: ProviderCredentialDAO) -> None:
    """Commit one connected Bot binding whose stored credential is supplied by the test.

    WHY: ``connect`` validates the token before persistence, so an absent or malformed stored token
        is reachable only from pre-existing or externally altered SQLite state. The binding caches the
        adapter's pure action contract exactly as ``connect`` does.
    """
    created_at: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    await repository.open()
    try:
        await repository.commit_connection_atomic(
            connection=ProviderConnectionDAO(
                connection_id=connection_id,
                provider_key=PROVIDER_KEY,
                account_label="@example_slo_bot",
                account_subject="123456789",
                auth_method=ConnectorAuthMethod.API_TOKEN,
                status=ConnectorStatus.CONNECTED,
                granted_scopes=(),
                created_at=created_at,
                updated_at=created_at,
            ),
            credential=credential,
            binding=ConnectorBindingDAO(
                connector_id=CONNECTOR_ID,
                connection_id=connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=TelegramBotConnectorAdapter().actions(),
                created_at=created_at,
                updated_at=created_at,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
    finally:
        await repository.close()


@pytest.mark.parametrize(
    ("stored_credential", "expected_error_type", "expected_error_code"),
    [
        (
            ProviderCredentialDAO(session_key="unrelated-session-secret"),
            ConnectorAuthError,
            "telegram_bot_token_missing",
        ),
        (
            ProviderCredentialDAO(access_token=_MALFORMED_STORED_TOKEN),
            ConnectorConfigError,
            "invalid_telegram_bot_token",
        ),
    ],
    ids=["absent_token", "malformed_token"],
)
async def test_stored_bot_token_guard_rejects_refresh_and_read_before_any_provider_request(
    tmp_path: Path,
    stored_credential: ProviderCredentialDAO,
    expected_error_type: type[ConnectorError],
    expected_error_code: str,
) -> None:
    """WHEN the stored Bot credential has no usable token, THEN refresh and read fail before HTTP."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789)
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    await _seed_bot_connection(connectors_dir=connectors_dir, credential=stored_credential)
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        http_transport=http_transport,
    )
    try:
        with pytest.raises(expected_error_type) as refresh_error:
            await connector_service.refresh(connector_id=CONNECTOR_ID)
        with pytest.raises(expected_error_type) as read_error:
            await connector_service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id=CONNECTOR_ID,
                    action_id=READ_ACTION,
                    tool_call_id="stored-token-guard-read",
                    arguments={"chat_id": 1234},
                )
            )
    finally:
        await connector_service.close()

    assert refresh_error.value.error_code == expected_error_code
    assert read_error.value.error_code == expected_error_code
    assert _MALFORMED_STORED_TOKEN not in f"{refresh_error.value!r}{read_error.value!r}"
    assert synthetic_bot_api.methods == []
    persisted_credential: ProviderCredentialDAO = (
        await find_bot_execution_context(connectors_dir=connectors_dir)
    ).credential
    assert persisted_credential.access_token == stored_credential.access_token
    assert persisted_credential.session_key == stored_credential.session_key
