"""Strict external HTTP boundary tests for Telegram Bot API token safety and uncertainty."""

from __future__ import annotations

import logging

import httpx
import pytest

from src.connectors.adapters.telegram_bot.client import (
    TelegramBotAPIClient,
    TelegramBotAPIError,
    TelegramBotUncertainWriteError,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorTransportError,
)
from tests.connectors.telegram_bot._bot_service import SYNTHETIC_BOT_TOKEN


@pytest.mark.asyncio
async def test_get_me_validates_bot_identity_and_token_stays_out_of_errors_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Use getMe on the HTTP fake while ensuring the URL token is absent from diagnostics."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Record no secret and return one synthetic Bot API identity."""
        assert request.url.path == f"/bot{SYNTHETIC_BOT_TOKEN}/getMe"
        return httpx.Response(
            status_code=200,
            json={"ok": True, "result": {"id": 123456789, "is_bot": True, "first_name": "Bot"}},
        )

    client: TelegramBotAPIClient = TelegramBotAPIClient(
        token=SYNTHETIC_BOT_TOKEN, transport=httpx.MockTransport(handler=respond)
    )
    try:
        assert (await client.get_me()).is_bot is True
    finally:
        await client.close()
    assert SYNTHETIC_BOT_TOKEN not in caplog.text
    assert SYNTHETIC_BOT_TOKEN not in repr(TelegramBotAPIError("safe_error"))


@pytest.mark.asyncio
async def test_get_me_classifies_401_as_safe_reauthentication_without_token_details() -> None:
    """Map HTTP 401 to a safe reauthentication error without provider response data."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Return a deliberate token rejection body with a secret marker that must not escape."""
        return httpx.Response(status_code=401, json={"ok": False, "description": SYNTHETIC_BOT_TOKEN})

    client: TelegramBotAPIClient = TelegramBotAPIClient(
        token=SYNTHETIC_BOT_TOKEN, transport=httpx.MockTransport(handler=respond)
    )
    try:
        with pytest.raises(ConnectorReauthRequiredError, match="telegram_bot_token_rejected") as auth_error:
            await client.get_me()
    finally:
        await client.close()
    assert SYNTHETIC_BOT_TOKEN not in str(auth_error.value)


@pytest.mark.asyncio
async def test_get_me_rejects_malformed_success_identity_without_echoing_payload() -> None:
    """Reject wrong Bot API response field types without exposing provider values."""
    client: TelegramBotAPIClient = TelegramBotAPIClient(
        token=SYNTHETIC_BOT_TOKEN,
        transport=httpx.MockTransport(
            handler=lambda _request: httpx.Response(
                status_code=200,
                json={
                    "ok": True,
                    "result": {
                        "id": True,
                        "is_bot": True,
                        "first_name": SYNTHETIC_BOT_TOKEN,
                    },
                },
            )
        ),
    )
    try:
        with pytest.raises(
            ConnectorTransportError, match="telegram_malformed_bot_identity"
        ) as malformed_error:
            await client.get_me()
    finally:
        await client.close()
    assert SYNTHETIC_BOT_TOKEN not in str(malformed_error.value)


@pytest.mark.asyncio
async def test_send_http_definite_rejection_is_not_marked_uncertain() -> None:
    """Treat valid Bot API 400/403 rejection as definite instead of a possible accepted write."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Return a definite documented Bot API request rejection."""
        return httpx.Response(
            status_code=400, json={"ok": False, "error_code": 400, "description": "bad request"}
        )

    client: TelegramBotAPIClient = TelegramBotAPIClient(
        token=SYNTHETIC_BOT_TOKEN, transport=httpx.MockTransport(handler=respond)
    )
    try:
        with pytest.raises(ConnectorConfigError, match="telegram_bot_request_rejected") as rejected_error:
            await client.send_message(chat_id=123, text="safe", reconciliation_ids={})
    finally:
        await client.close()
    assert not isinstance(rejected_error.value, TelegramBotUncertainWriteError)


@pytest.mark.asyncio
async def test_send_timeout_after_submission_retains_reconciliation_ids_and_no_replay() -> None:
    """Keep known chat identifiers and recovery instructions on an ambiguous transport outcome."""
    call_count: int = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """Simulate one submitted request whose provider response is lost."""
        nonlocal call_count
        call_count += 1
        raise httpx.ReadTimeout("transport response lost", request=request)

    client: TelegramBotAPIClient = TelegramBotAPIClient(
        token=SYNTHETIC_BOT_TOKEN, transport=httpx.MockTransport(handler=respond)
    )
    reconciliation_ids: dict[str, str] = {}
    try:
        with pytest.raises(TelegramBotUncertainWriteError) as uncertain_error:
            await client.send_message(
                chat_id=123, text="do not echo secret text", reconciliation_ids=reconciliation_ids
            )
    finally:
        await client.close()
    assert call_count == 1
    assert uncertain_error.value.reconciliation_ids == {"chat_id": "123"}
    assert (
        uncertain_error.value.verification_hint == "Do not blindly resend; check the chat before resending."
    )
    assert "do not echo secret text" not in str(uncertain_error.value)


@pytest.mark.asyncio
async def test_send_reply_payload_uses_bot_api_reply_parameters_shape() -> None:
    """Encode reply using Bot API's reply_parameters instead of a TDLib reply field."""
    request_payloads: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Capture the external request and acknowledge one synthetic reply."""
        import json

        request_payload: dict[str, object] = json.loads(request.content.decode("utf-8"))
        request_payloads.append(request_payload)
        return httpx.Response(
            status_code=200,
            json={
                "ok": True,
                "result": {
                    "message_id": 11,
                    "date": 1800000000,
                    "chat": {"id": 123, "type": "private"},
                    "text": request_payload["text"],
                },
            },
        )

    client: TelegramBotAPIClient = TelegramBotAPIClient(
        token=SYNTHETIC_BOT_TOKEN, transport=httpx.MockTransport(handler=respond)
    )
    try:
        await client.reply_message(
            chat_id=123,
            reply_to_message_id=9,
            text="reply text",
            reconciliation_ids={},
        )
    finally:
        await client.close()
    assert request_payloads == [{"chat_id": 123, "reply_parameters": {"message_id": 9}, "text": "reply text"}]


@pytest.mark.asyncio
async def test_httpx_request_log_is_emitted_with_bot_token_redacted(caplog: pytest.LogCaptureFixture) -> None:
    """Prove httpx's INFO request record is actually emitted and its URL token segment is masked."""
    caplog.set_level(logging.INFO, logger="httpx")
    client: TelegramBotAPIClient = TelegramBotAPIClient(
        token=SYNTHETIC_BOT_TOKEN,
        transport=httpx.MockTransport(
            handler=lambda _request: httpx.Response(
                status_code=200,
                json={"ok": True, "result": {"id": 123456789, "is_bot": True, "first_name": "Bot"}},
            )
        ),
    )
    try:
        await client.get_me()
    finally:
        await client.close()
    assert "/bot<redacted>/getMe" in caplog.text
    assert SYNTHETIC_BOT_TOKEN not in caplog.text


@pytest.mark.parametrize(
    "unsafe_base_url",
    ["http://api.telegram.org", "ftp://api.telegram.org", "https://", "api.telegram.org"],
)
def test_client_refuses_non_https_bot_api_origin_before_any_request(unsafe_base_url: str) -> None:
    """Never place the bot token in a URL that is not an HTTPS origin."""
    with pytest.raises(ConnectorConfigError, match="telegram_bot_api_url_must_be_https"):
        TelegramBotAPIClient(token=SYNTHETIC_BOT_TOKEN, base_url=unsafe_base_url)


@pytest.mark.asyncio
@pytest.mark.parametrize("connect_failure", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_send_connection_failure_before_dispatch_is_definite_not_uncertain(
    connect_failure: type[httpx.TransportError],
) -> None:
    """A send that never reached Telegram is a definite failure, not an outcome to reconcile."""
    call_count: int = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """Fail while connecting, before any request bytes reach the provider."""
        nonlocal call_count
        call_count += 1
        raise connect_failure("connection refused", request=request)

    client: TelegramBotAPIClient = TelegramBotAPIClient(
        token=SYNTHETIC_BOT_TOKEN, transport=httpx.MockTransport(handler=respond)
    )
    try:
        with pytest.raises(TelegramBotAPIError, match="telegram_bot_transport_error") as send_error:
            await client.send_message(chat_id=123, text="never sent", reconciliation_ids={})
    finally:
        await client.close()
    assert call_count == 1
    assert not isinstance(send_error.value, TelegramBotUncertainWriteError)
