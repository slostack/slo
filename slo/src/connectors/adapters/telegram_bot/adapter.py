"""Connector adapter for Telegram Bot API accounts and bounded chat actions."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Callable, Final, Optional

from pydantic import BaseModel, ValidationError

from src.connectors.adapters.telegram_bot.client import (
    DEFAULT_TELEGRAM_BOT_API_URL,
    TelegramBotAPIClient,
    TelegramBotUncertainWriteError,
)
from src.connectors.adapters.telegram_bot.dao import (
    TelegramBotIdentityDAO,
    TelegramChatResultDAO,
    TelegramGetChatDataDAO,
    TelegramGetChatInputDAO,
    TelegramMessageResultDAO,
    TelegramReplyMessageInputDAO,
    TelegramSendMessageDataDAO,
    TelegramSendMessageInputDAO,
)
from src.connectors.dao import (
    MAX_CONFIRMATION_PREVIEW_CHARS,
    ActionConfirmationPreviewDAO,
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    AuthResultDAO,
    ConfirmationPreviewContentSectionDAO,
    ConfirmationPreviewFieldDAO,
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorTransportMode,
    PreparedActionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
    canonical_json_bytes,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorRevokeUnsupportedError,
    ConnectorUncertainWriteError,
    ConnectorTransportError,
    UnknownConnectorActionError,
)
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.redactor import SecretRedactor

CONNECTOR_ID: Final[str] = "telegram_bot"
PROVIDER_KEY: Final[str] = "telegram_bot"
DISPLAY_NAME: Final[str] = "Telegram Bot"
READ_ACTION: Final[str] = "telegram_get_chat"
SEND_ACTION: Final[str] = "telegram_send_message"
REPLY_ACTION: Final[str] = "telegram_reply_message"
TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9]{5,15}:[A-Za-z0-9_-]{20,}$")
RECONCILIATION_GUIDANCE: Final[str] = "Do not blindly resend; check the chat before resending."
_BOT_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]{4,14}$")

TELEGRAM_BOT_DESCRIPTOR: Final[ConnectorDescriptorDAO] = ConnectorDescriptorDAO(
    connector_id=CONNECTOR_ID,
    display_name=DISPLAY_NAME,
    provider_key=PROVIDER_KEY,
    supported_auth_methods=(ConnectorAuthMethod.API_TOKEN,),
    default_transport_mode=ConnectorTransportMode.NATIVE,
    default_scopes=(),
)
_ACTION_INPUTS: Final[dict[str, type[BaseModel]]] = {
    READ_ACTION: TelegramGetChatInputDAO,
    SEND_ACTION: TelegramSendMessageInputDAO,
    REPLY_ACTION: TelegramReplyMessageInputDAO,
}
_ACTION_CLASSES: Final[dict[str, ConnectorActionClass]] = {
    READ_ACTION: ConnectorActionClass.READ,
    SEND_ACTION: ConnectorActionClass.MUTATING,
    REPLY_ACTION: ConnectorActionClass.MUTATING,
}
_ACTION_DESCRIPTIONS: Final[dict[str, str]] = {
    READ_ACTION: (
        "Read details for one known Telegram chat by numeric chat id or public @username. "
        "Bots cannot list arbitrary chats or read chat history."
    ),
    SEND_ACTION: (
        "Send plain text to a known Telegram chat id or @username. "
        "The bot must already have access to the chat."
    ),
    REPLY_ACTION: (
        "Send plain text as a reply to a known Telegram message in a known chat. "
        "The bot must already have access to the chat."
    ),
}


class TelegramBotConnectorAdapter:
    """Authenticate and call the Telegram Bot API without sharing state with channel bots.

    The connector stores its token only in ``ProviderCredentialDAO``; every API call is one HTTPS request,
    and all write payloads are frozen by ``prepare_action`` before confirmation.
    """

    def __init__(
        self,
        *,
        client_factory: Optional[Callable[[str], TelegramBotAPIClient]] = None,
        api_base_url: str = DEFAULT_TELEGRAM_BOT_API_URL,
        timeout_seconds: float = 15.0,
    ) -> None:
        """Capture a provider client factory without opening network resources.

        Args:
            client_factory (Optional[Callable[[str], TelegramBotAPIClient]]): One external HTTP client factory.
                Defaults to ``TelegramBotAPIClient`` with public HTTPS.
            api_base_url (str): Bot API origin for the default client. Defaults to Telegram HTTPS.
            timeout_seconds (float): Request deadline. Defaults to 15 seconds.
        """
        self._client_factory: Callable[[str], TelegramBotAPIClient] = client_factory or (
            lambda token: TelegramBotAPIClient(
                token=token, base_url=api_base_url, timeout_seconds=timeout_seconds
            )
        )
        self._owned_clients: set[TelegramBotAPIClient] = set()

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Declare the isolated Bot API account identity and non-scoped token authentication."""
        return TELEGRAM_BOT_DESCRIPTOR

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Declare one known-chat read and two default-confirmed text mutations."""
        return tuple(
            ConnectorActionSpecDAO(
                action_id=action_id,
                description=_ACTION_DESCRIPTIONS[action_id],
                action_class=_ACTION_CLASSES[action_id],
                input_json_schema=_ACTION_INPUTS[action_id].model_json_schema(),
            )
            for action_id in (READ_ACTION, SEND_ACTION, REPLY_ACTION)
        )

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Validate one masked-input Bot API token with getMe before returning it for SQLite persistence.

        Args:
            request (AdapterAuthRequestDAO): Connector identity and default empty scopes.
            callbacks (AuthCallbacksProtocol): Interactive secret prompt supplied by CLI or TUI.

        Returns:
            AuthResultDAO: Verified bot identity, empty granted scopes and the token credential.

        Raises:
            ConnectorAuthError: Telegram rejects the token or getMe returns a non-bot.
            ConnectorConfigError: Token syntax or connector identity is invalid.
            ConnectorTransportError: getMe cannot return a strict bot identity response.
        """
        if request.connector_id != CONNECTOR_ID or request.provider_key != PROVIDER_KEY:
            raise ConnectorConfigError("telegram_bot_identity_mismatch")
        if request.requested_scopes:
            raise ConnectorConfigError("telegram_bot_scopes_unsupported")
        if request.auth_method not in (None, ConnectorAuthMethod.API_TOKEN):
            raise ConnectorConfigError("unsupported_auth_method")
        bot_token: str = await callbacks.prompt_secret(
            prompt_label="Telegram Bot API token from BotFather", field_name="api_token"
        )
        self._validate_bot_token(bot_token=bot_token)
        self._register_bot_token_for_redaction(bot_token=bot_token)
        telegram_client: TelegramBotAPIClient = self._build_client(bot_token=bot_token)
        try:
            bot_identity: TelegramBotIdentityDAO = await telegram_client.get_me()
        finally:
            await self._close_client(telegram_client=telegram_client)
        bot_id: str = str(bot_identity.id)
        if not _BOT_ID_PATTERN.fullmatch(bot_id):
            raise ConnectorAuthError("telegram_bot_identity_invalid")
        account_label: str = f"@{bot_identity.username}" if bot_identity.username else bot_identity.first_name
        return AuthResultDAO(
            account_label=account_label,
            account_subject=bot_id,
            auth_method=ConnectorAuthMethod.API_TOKEN,
            transport_mode=ConnectorTransportMode.NATIVE,
            granted_scopes=(),
            expires_at=None,
            credential=ProviderCredentialDAO(access_token=bot_token),
        )

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Validate the stored API token again without inventing an OAuth refresh token or rotating it."""
        bot_token: str = self._require_stored_bot_token(credential=context.credential)
        self._register_bot_token_for_redaction(bot_token=bot_token)
        telegram_client: TelegramBotAPIClient = self._build_client(bot_token=bot_token)
        try:
            bot_identity: TelegramBotIdentityDAO = await telegram_client.get_me()
        finally:
            await self._close_client(telegram_client=telegram_client)
        if str(bot_identity.id) != context.connection.account_subject:
            raise ConnectorAuthError("telegram_bot_identity_changed")
        return RefreshResultDAO(
            credential=context.credential,
            expires_at=None,
            granted_scopes=None,
        )

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Refuse a false remote-revoke claim; Telegram Bot API tokens must be rotated with BotFather."""
        del context
        raise ConnectorRevokeUnsupportedError("telegram_bot_remote_revoke_unsupported")

    async def prepare_action(
        self, *, context: ConnectorExecutionContextDAO, action_id: str, arguments: Mapping[str, object]
    ) -> AdapterPreparedActionDAO:
        """Validate action input and freeze the exact payload and full confirmation preview without HTTP."""
        del context
        action_input: BaseModel = self._validate_action_input(action_id=action_id, arguments=arguments)
        canonical_arguments: dict[str, object] = action_input.model_dump(mode="json")
        wire_payload: dict[str, object] = self._build_wire_payload(
            action_id=action_id, action_input=action_input
        )
        fields: tuple[ConfirmationPreviewFieldDAO, ...] = self._build_preview_fields(
            action_id=action_id, action_input=action_input
        )
        message_text: Optional[str] = getattr(action_input, "text", None)
        preview: ActionConfirmationPreviewDAO = self._build_confirmation_preview(
            action_id=action_id, fields=fields, message_text=message_text
        )
        audit_summary: str = f"{action_id} for Telegram chat {getattr(action_input, 'chat_id')}"
        return AdapterPreparedActionDAO(
            connector_id=CONNECTOR_ID,
            action_id=action_id,
            canonical_arguments_json=canonical_json_bytes(value=canonical_arguments).decode("utf-8"),
            wire_plan_json=canonical_json_bytes(value=wire_payload).decode("utf-8"),
            confirmation_preview=preview,
            audit_summary_redacted=audit_summary[:512],
        )

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Execute getChat directly or transmit one approved frozen send and return typed data."""
        action_class: Optional[ConnectorActionClass] = _ACTION_CLASSES.get(action_id)
        if action_class is None:
            raise UnknownConnectorActionError("unknown_telegram_bot_action")
        PreparedActionDAO.validate_dispatch_contract(
            action_class=action_class, arguments=arguments, prepared_action=prepared_action
        )
        if prepared_action is not None and prepared_action.action_id != action_id:
            raise ConnectorConfigError("prepared_action_mismatch")
        action_input: BaseModel = self._validate_action_input(
            action_id=action_id,
            arguments=(
                json.loads(prepared_action.canonical_arguments_json)
                if prepared_action is not None
                else arguments or {}
            ),
        )
        bot_token: str = self._require_stored_bot_token(credential=context.credential)
        self._register_bot_token_for_redaction(bot_token=bot_token)
        telegram_client: TelegramBotAPIClient = self._build_client(bot_token=bot_token)
        try:
            if action_class is ConnectorActionClass.READ:
                if not isinstance(action_input, TelegramGetChatInputDAO):
                    raise ConnectorConfigError("invalid_telegram_bot_arguments")
                return await self._execute_get_chat(
                    telegram_client=telegram_client,
                    action_input=action_input,
                )
            if prepared_action is None:
                raise ConnectorConfigError("prepared_action_required_for_mutating_action")
            try:
                return await self._execute_prepared_write(
                    telegram_client=telegram_client,
                    action_id=action_id,
                    prepared_action=prepared_action,
                    context=context,
                )
            except ConnectorUncertainWriteError as error:
                raise self._build_uncertain_send_error(
                    error=error,
                    reconciliation_ids=context.reconciliation_ids,
                ) from None
        finally:
            await self._close_client(telegram_client=telegram_client)

    async def close(self) -> None:
        """Close all remaining per-operation HTTP clients owned by this adapter."""
        close_errors: list[BaseException] = []
        for telegram_client in tuple(self._owned_clients):
            try:
                await telegram_client.close()
            except BaseException as error:
                close_errors.append(error)
            finally:
                self._owned_clients.discard(telegram_client)
        if close_errors:
            raise close_errors[0]

    @staticmethod
    def _build_uncertain_send_error(
        *, error: ConnectorUncertainWriteError, reconciliation_ids: dict[str, str]
    ) -> TelegramBotUncertainWriteError:
        """Combine known pre-dispatch handles with uncertainty reported by the HTTP client."""
        observed_reconciliation_ids: object = getattr(error, "reconciliation_ids", {})
        if isinstance(observed_reconciliation_ids, Mapping):
            reconciliation_ids.update(
                {
                    recovery_key: recovery_value
                    for recovery_key, recovery_value in observed_reconciliation_ids.items()
                    if isinstance(recovery_key, str) and isinstance(recovery_value, str)
                }
            )
        verification_hint: object = getattr(error, "verification_hint", RECONCILIATION_GUIDANCE)
        return TelegramBotUncertainWriteError(
            error.error_code or "telegram_bot_send_uncertain",
            reconciliation_ids=reconciliation_ids,
            verification_hint=(
                verification_hint if isinstance(verification_hint, str) else RECONCILIATION_GUIDANCE
            ),
        )

    @staticmethod
    def _validate_bot_token(*, bot_token: str) -> None:
        """Reject malformed BotFather token syntax without echoing the supplied token."""
        if not TOKEN_PATTERN.fullmatch(bot_token):
            raise ConnectorConfigError("invalid_telegram_bot_token")

    @staticmethod
    def _require_stored_bot_token(*, credential: ProviderCredentialDAO) -> str:
        """Return the stored, correctly shaped token before any HTTP client is created.

        Raises:
            ConnectorAuthError: The stored credential carries no token.
            ConnectorConfigError: The stored token has invalid BotFather syntax.
        """
        bot_token: Optional[str] = credential.access_token
        if bot_token is None:
            raise ConnectorAuthError("telegram_bot_token_missing")
        TelegramBotConnectorAdapter._validate_bot_token(bot_token=bot_token)
        return bot_token

    @staticmethod
    def _register_bot_token_for_redaction(*, bot_token: str) -> None:
        """Add the transient bot token to the active service redactor before HTTP logging begins."""
        active_redactor: Optional[SecretRedactor] = SecretRedactor.active()
        if active_redactor is not None:
            active_redactor.register_secret(value=bot_token)

    def _build_client(self, *, bot_token: str) -> TelegramBotAPIClient:
        """Build and retain one client so its owned connection pool has a clear close owner."""
        telegram_client: TelegramBotAPIClient = self._client_factory(bot_token)
        self._owned_clients.add(telegram_client)
        return telegram_client

    async def _close_client(self, *, telegram_client: TelegramBotAPIClient) -> None:
        """Close one operation client and remove it from this adapter's owned set."""
        try:
            await telegram_client.close()
        finally:
            self._owned_clients.discard(telegram_client)

    @staticmethod
    def _validate_action_input(*, action_id: str, arguments: Mapping[str, object]) -> BaseModel:
        """Validate strict action fields while removing provider or user values from diagnostics."""
        input_model: Optional[type[BaseModel]] = _ACTION_INPUTS.get(action_id)
        if input_model is None:
            raise UnknownConnectorActionError("unknown_telegram_bot_action")
        try:
            return input_model.model_validate(dict(arguments))
        except ValidationError:
            raise ConnectorConfigError("invalid_telegram_bot_arguments") from None

    @staticmethod
    def _build_wire_payload(*, action_id: str, action_input: BaseModel) -> dict[str, object]:
        """Build one exact Bot API JSON body from its validated DAO."""
        wire_payload: dict[str, object] = action_input.model_dump(mode="json")
        if action_id == READ_ACTION:
            return wire_payload
        wire_payload.pop("text", None)
        if action_id == REPLY_ACTION:
            wire_payload["reply_parameters"] = {"message_id": wire_payload.pop("reply_to_message_id")}
        wire_payload["text"] = getattr(action_input, "text")
        return wire_payload

    @staticmethod
    def _build_preview_fields(
        *, action_id: str, action_input: BaseModel
    ) -> tuple[ConfirmationPreviewFieldDAO, ...]:
        """Describe only the recipient and optional reply reference before full message content."""
        fields: list[ConfirmationPreviewFieldDAO] = [
            ConfirmationPreviewFieldDAO(label="Chat", value=str(getattr(action_input, "chat_id")))
        ]
        reply_to_message_id: Optional[int] = getattr(action_input, "reply_to_message_id", None)
        if action_id == REPLY_ACTION and reply_to_message_id is not None:
            fields.append(
                ConfirmationPreviewFieldDAO(label="Reply To Message ID", value=str(reply_to_message_id))
            )
        return tuple(fields)

    @staticmethod
    def _build_confirmation_preview(
        *,
        action_id: str,
        fields: tuple[ConfirmationPreviewFieldDAO, ...],
        message_text: Optional[str],
    ) -> ActionConfirmationPreviewDAO:
        """Build a full plain-text preview with exact UTF-8 metrics for the approved send."""
        content_sections: tuple[ConfirmationPreviewContentSectionDAO, ...] = ()
        if message_text is not None:
            content_bytes: bytes = message_text.encode("utf-8")
            content_sections = (
                ConfirmationPreviewContentSectionDAO(
                    title="Message",
                    content=message_text,
                    content_format="plain",
                    char_count=len(message_text),
                    byte_count=len(content_bytes),
                    content_sha256=hashlib.sha256(content_bytes).hexdigest(),
                ),
            )
        headline: str = _ACTION_DESCRIPTIONS[action_id]
        preview_parts: list[str] = [headline]
        preview_parts.extend(f"{field.label}: {field.value}" for field in fields)
        preview_parts.extend(section.content for section in content_sections)
        total_chars: int = sum(len(preview_part) for preview_part in preview_parts)
        total_bytes: int = sum(len(preview_part.encode("utf-8")) for preview_part in preview_parts)
        return ActionConfirmationPreviewDAO(
            headline=headline,
            target_fields=fields,
            content_sections=content_sections,
            total_chars=total_chars,
            total_bytes=total_bytes,
            is_oversized=total_chars > MAX_CONFIRMATION_PREVIEW_CHARS,
        )

    async def _execute_get_chat(
        self, *, telegram_client: TelegramBotAPIClient, action_input: BaseModel
    ) -> ConnectorActionResultDAO:
        """Fetch one explicitly selected chat and return its capability limit alongside it."""
        if not isinstance(action_input, TelegramGetChatInputDAO):
            raise ConnectorConfigError("invalid_telegram_bot_arguments")
        chat_result: TelegramChatResultDAO = await telegram_client.get_chat(chat_id=action_input.chat_id)
        data: TelegramGetChatDataDAO = TelegramGetChatDataDAO(
            chat=chat_result,
            capability_note=(
                "This bot can access only chats known to it. The Bot API cannot list arbitrary chats, "
                "read chat history, or search chats and messages."
            ),
        )
        return ConnectorActionResultDAO(
            connector_id=CONNECTOR_ID,
            action_id=READ_ACTION,
            summary=f"Read Telegram chat {chat_result.id}.",
            data=data.model_dump(mode="json"),
        )

    async def _execute_prepared_write(
        self,
        *,
        telegram_client: TelegramBotAPIClient,
        action_id: str,
        prepared_action: PreparedActionDAO,
        context: ConnectorExecutionContextDAO,
    ) -> ConnectorActionResultDAO:
        """Send the service-approved canonical wire payload once and retain Bot API ids."""
        if prepared_action.connector_id != CONNECTOR_ID or prepared_action.action_id != action_id:
            raise ConnectorConfigError("prepared_action_mismatch")
        prepared_action.verify_integrity()
        wire_payload: object = json.loads(prepared_action.wire_plan_json)
        action_input: BaseModel = self._validate_action_input(
            action_id=action_id,
            arguments=json.loads(prepared_action.canonical_arguments_json),
        )
        expected_wire_payload: dict[str, object] = self._build_wire_payload(
            action_id=action_id, action_input=action_input
        )
        if not isinstance(wire_payload, dict) or wire_payload != expected_wire_payload:
            raise ConnectorConfigError("prepared_action_wire_plan_mismatch")
        # Reply extends send, so the narrower reply input must be matched first.
        if isinstance(action_input, TelegramReplyMessageInputDAO):
            telegram_message: TelegramMessageResultDAO = await telegram_client.reply_message(
                chat_id=action_input.chat_id,
                reply_to_message_id=action_input.reply_to_message_id,
                text=action_input.text,
                reconciliation_ids=context.reconciliation_ids,
            )
        elif isinstance(action_input, TelegramSendMessageInputDAO):
            telegram_message = await telegram_client.send_message(
                chat_id=action_input.chat_id,
                text=action_input.text,
                reconciliation_ids=context.reconciliation_ids,
            )
        else:
            raise UnknownConnectorActionError("unknown_telegram_bot_action")
        data: TelegramSendMessageDataDAO = TelegramSendMessageDataDAO(
            message=telegram_message,
            reconciliation_ids=context.reconciliation_ids,
        )
        return ConnectorActionResultDAO(
            connector_id=CONNECTOR_ID,
            action_id=action_id,
            summary=f"Telegram accepted message {telegram_message.message_id} in chat {telegram_message.chat.id}.",
            data=data.model_dump(mode="json"),
            reconciliation_ids=context.reconciliation_ids,
        )
