"""One-attempt Telegram Bot API HTTP client with strict, credential-safe responses."""

from __future__ import annotations

import logging
import re
from typing import Optional

import httpx
from pydantic import ValidationError

from src.connectors.adapters.telegram_bot.dao import (
    TelegramBotIdentityDAO,
    TelegramChatResultDAO,
    TelegramGetChatInputDAO,
    TelegramMessageResultDAO,
    TelegramReplyMessageInputDAO,
    TelegramSendMessageInputDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorTransportError,
    ConnectorUncertainWriteError,
)

DEFAULT_TELEGRAM_BOT_API_URL: str = "https://api.telegram.org"
_REQUEST_TIMEOUT_SECONDS: float = 15.0
_BOT_TOKEN_URL_SEGMENT: re.Pattern[str] = re.compile(r"/bot[^/\s]+")


class TelegramBotAPIError(ConnectorTransportError):
    """Carry a safe Bot API definite failure without provider response text."""

    __slots__ = ()


class TelegramBotUncertainWriteError(ConnectorUncertainWriteError):
    """Retain chat/message reconciliation data when a transmitted send lacks an acknowledgement."""

    __slots__ = ("reconciliation_ids", "verification_hint")

    def __init__(
        self,
        error_code: str,
        *,
        reconciliation_ids: Optional[dict[str, str]] = None,
        verification_hint: str,
    ) -> None:
        """Build an uncertain-write error without retaining message text or the bot token."""
        super().__init__(error_code)
        self.reconciliation_ids: dict[str, str] = dict(reconciliation_ids or {})
        self.verification_hint: str = verification_hint


class _TelegramBotTokenLogFilter(logging.Filter):
    """Remove Bot API token URL segments from httpx log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact request text before httpx emits its record."""
        message: str = record.getMessage()
        if "/bot" not in message:
            return True
        record.msg = _BOT_TOKEN_URL_SEGMENT.sub("/bot<redacted>", message)
        record.args = None
        return True


def _install_token_log_filter() -> None:
    """Install one idempotent redactor for httpx request messages."""
    httpx_logger: logging.Logger = logging.getLogger("httpx")
    if not any(
        isinstance(existing_filter, _TelegramBotTokenLogFilter) for existing_filter in httpx_logger.filters
    ):
        httpx_logger.addFilter(_TelegramBotTokenLogFilter())


class TelegramBotAPIClient:
    """Own Bot API request encoding and response validation; never retry or log token URLs."""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = DEFAULT_TELEGRAM_BOT_API_URL,
        timeout_seconds: float = _REQUEST_TIMEOUT_SECONDS,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        """Capture one Bot token and optional HTTP transport without opening a connection.

        Args:
            token (str): Bot API token; never returned or included in an error.
            base_url (str): Telegram API origin. Defaults to the public Bot API origin.
            timeout_seconds (float): Per-request deadline. Defaults to 15 seconds.
            transport (Optional[httpx.AsyncBaseTransport]): Test transport at the HTTP boundary.
                Defaults to real HTTPS.

        Raises:
            ValueError: The request timeout is not positive.
            ConnectorConfigError: The API origin is not an HTTPS URL with a host.
        """
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._ensure_https_origin(base_url=base_url)
        self._token: str = token
        self._base_url: str = base_url.rstrip("/")
        self._timeout_seconds: float = timeout_seconds
        self._transport: Optional[httpx.AsyncBaseTransport] = transport
        self._http_client: Optional[httpx.AsyncClient] = None
        _install_token_log_filter()

    async def get_me(self) -> TelegramBotIdentityDAO:
        """Validate the configured token and return Telegram's strict bot identity fields."""
        result: object = await self._call(method="getMe", payload={})
        if not isinstance(result, dict):
            raise ConnectorTransportError("telegram_malformed_bot_identity")
        try:
            return TelegramBotIdentityDAO.model_validate(result)
        except ValidationError:
            if isinstance(result.get("is_bot"), bool) and result.get("is_bot") is False:
                raise ConnectorAuthError("telegram_bot_identity_invalid") from None
            raise ConnectorTransportError("telegram_malformed_bot_identity") from None

    async def get_chat(self, *, chat_id: int | str) -> TelegramChatResultDAO:
        """Read details for one explicitly named chat the bot can access."""
        chat_input: TelegramGetChatInputDAO = TelegramGetChatInputDAO(chat_id=chat_id)
        result: object = await self._call(method="getChat", payload=chat_input.model_dump(mode="json"))
        try:
            return TelegramChatResultDAO.model_validate(result)
        except ValidationError:
            raise ConnectorTransportError("telegram_malformed_chat_response") from None

    async def send_message(
        self,
        *,
        chat_id: int | str,
        text: str,
        reconciliation_ids: dict[str, str],
    ) -> TelegramMessageResultDAO:
        """Send one frozen text message once and retain its chat id if acknowledgement is lost."""
        send_input: TelegramSendMessageInputDAO = TelegramSendMessageInputDAO(chat_id=chat_id, text=text)
        reconciliation_ids["chat_id"] = str(send_input.chat_id)
        result: object = await self._call_write(
            method="sendMessage",
            payload=send_input.model_dump(mode="json"),
            reconciliation_ids=reconciliation_ids,
        )
        return self._validate_message_result(result=result, reconciliation_ids=reconciliation_ids)

    async def reply_message(
        self,
        *,
        chat_id: int | str,
        reply_to_message_id: int,
        text: str,
        reconciliation_ids: dict[str, str],
    ) -> TelegramMessageResultDAO:
        """Send one frozen reply once and preserve chat/message handles when its outcome is unknown."""
        reply_input: TelegramReplyMessageInputDAO = TelegramReplyMessageInputDAO(
            chat_id=chat_id, reply_to_message_id=reply_to_message_id, text=text
        )
        reconciliation_ids.update(
            {"chat_id": str(reply_input.chat_id), "reply_to_message_id": str(reply_input.reply_to_message_id)}
        )
        result: object = await self._call_write(
            method="sendMessage",
            payload={
                **TelegramSendMessageInputDAO(chat_id=reply_input.chat_id, text=reply_input.text).model_dump(
                    mode="json"
                ),
                "reply_parameters": {"message_id": reply_input.reply_to_message_id},
            },
            reconciliation_ids=reconciliation_ids,
        )
        return self._validate_message_result(result=result, reconciliation_ids=reconciliation_ids)

    async def close(self) -> None:
        """Close the owned HTTP pool; injected transports remain caller-owned."""
        if self._http_client is None:
            return
        await self._http_client.aclose()
        self._http_client = None

    async def _call_write(
        self, *, method: str, payload: dict[str, object], reconciliation_ids: dict[str, str]
    ) -> object:
        """Call one mutating endpoint and classify only trustworthy HTTP rejections as definite."""
        try:
            return await self._call(method=method, payload=payload)
        except ConnectorReauthRequiredError:
            raise
        except ConnectorConfigError:
            raise
        except ConnectorTransportError as error:
            if isinstance(error, ConnectorUncertainWriteError):
                raise TelegramBotUncertainWriteError(
                    error.error_code or "telegram_send_uncertain",
                    reconciliation_ids=reconciliation_ids,
                    verification_hint="Do not blindly resend; check the chat before resending.",
                ) from None
            raise TelegramBotAPIError(error.error_code or "telegram_send_rejected") from None

    async def _call(self, *, method: str, payload: dict[str, object]) -> object:
        """POST one Bot API method and return only a validated success envelope result."""
        http_client: httpx.AsyncClient = self._get_http_client()
        try:
            response: httpx.Response = await http_client.post(
                url=f"{self._base_url}/bot{self._token}/{method}",
                json=payload,
                timeout=self._timeout_seconds,
                follow_redirects=False,
            )
            response.raise_for_status()
            response_body: object = response.json()
        except httpx.HTTPStatusError as error:
            status_code: int = error.response.status_code
            if status_code == 401:
                raise ConnectorReauthRequiredError("telegram_bot_token_rejected") from None
            if status_code in {400, 403}:
                raise ConnectorConfigError("telegram_bot_request_rejected") from None
            if method == "getMe" and status_code < 500:
                raise ConnectorAuthError("telegram_bot_token_rejected") from None
            if method == "sendMessage" and status_code < 500:
                raise ConnectorConfigError("telegram_bot_send_rejected") from None
            if method == "sendMessage":
                raise TelegramBotUncertainWriteError(
                    "telegram_bot_send_uncertain",
                    reconciliation_ids={},
                    verification_hint="Do not blindly resend; check the chat before resending.",
                ) from None
            raise ConnectorTransportError("telegram_bot_http_error") from None
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # The connection never opened, so no request bytes reached Telegram: definite, never uncertain.
            raise ConnectorTransportError("telegram_bot_transport_error") from None
        except (httpx.HTTPError, ValueError):
            if method == "sendMessage":
                raise TelegramBotUncertainWriteError(
                    "telegram_bot_send_uncertain",
                    reconciliation_ids={},
                    verification_hint="Do not blindly resend; check the chat before resending.",
                ) from None
            raise ConnectorTransportError("telegram_bot_transport_error") from None
        if not isinstance(response_body, dict) or not isinstance(response_body.get("ok"), bool):
            if method == "sendMessage":
                raise TelegramBotUncertainWriteError(
                    "telegram_bot_send_malformed_response",
                    reconciliation_ids={},
                    verification_hint="Do not blindly resend; check the chat before resending.",
                ) from None
            raise ConnectorTransportError("telegram_malformed_response")
        if response_body["ok"] is not True:
            error_code: object = response_body.get("error_code")
            if error_code == 401:
                raise ConnectorReauthRequiredError("telegram_bot_token_rejected")
            if method == "getMe" and isinstance(error_code, int) and 400 <= error_code < 500:
                raise ConnectorAuthError("telegram_bot_token_rejected")
            if error_code in {400, 403}:
                raise ConnectorConfigError("telegram_bot_request_rejected")
            if method == "sendMessage":
                raise ConnectorConfigError("telegram_bot_send_rejected")
            raise ConnectorTransportError("telegram_bot_request_failed")
        if "result" not in response_body:
            if method == "sendMessage":
                raise TelegramBotUncertainWriteError(
                    "telegram_bot_send_malformed_response",
                    reconciliation_ids={},
                    verification_hint="Do not blindly resend; check the chat before resending.",
                )
            raise ConnectorTransportError("telegram_malformed_response")
        return response_body["result"]

    @staticmethod
    def _validate_message_result(
        *, result: object, reconciliation_ids: dict[str, str]
    ) -> TelegramMessageResultDAO:
        """Validate an accepted message and add its server id for safe reconciliation."""
        try:
            message_result: TelegramMessageResultDAO = TelegramMessageResultDAO.model_validate(result)
        except ValidationError:
            raise TelegramBotUncertainWriteError(
                "telegram_bot_send_malformed_result",
                reconciliation_ids=reconciliation_ids,
                verification_hint="Do not blindly resend; check the chat before resending.",
            ) from None
        reconciliation_ids["message_id"] = str(message_result.message_id)
        return message_result

    @staticmethod
    def _ensure_https_origin(*, base_url: str) -> None:
        """Refuse any origin that would carry the token-bearing URL path over a non-HTTPS channel."""
        try:
            parsed_url: httpx.URL = httpx.URL(base_url)
        except httpx.InvalidURL:
            raise ConnectorConfigError("telegram_bot_api_url_must_be_https") from None
        if parsed_url.scheme != "https" or not parsed_url.host:
            raise ConnectorConfigError("telegram_bot_api_url_must_be_https")

    def _get_http_client(self) -> httpx.AsyncClient:
        """Return the lazily owned client configured with the injected transport if present."""
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(transport=self._transport, timeout=self._timeout_seconds)
        return self._http_client


__all__ = ["DEFAULT_TELEGRAM_BOT_API_URL", "TelegramBotAPIClient", "TelegramBotAPIError"]
