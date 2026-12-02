"""ConnectorAdapter for Telegram user accounts over pinned TDLib v1.8.0."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import stat
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Final, NoReturn, Optional, Protocol, cast

import pydantic
from pydantic import BaseModel, ConfigDict, Field

from src.connectors.adapters.telegram_tdlib.client import (
    RETAINED_CLOSE_REGISTRY,
    TdlibCopiedSessionLoggedOutError,
    TdlibSessionClient,
)
from src.connectors.adapters.telegram_tdlib.config import (
    API_HASH_ENV_VAR,
    API_ID_ENV_VAR,
    TdlibSessionKeyCodec,
    TelegramTdlibConfigDAO,
)
from src.connectors.adapters.telegram_tdlib.dao import (
    TelegramGetChatMessagesArgsDAO,
    TelegramListChatsArgsDAO,
    TelegramReadResultDAO,
    TelegramReplyMessageArgsDAO,
    TelegramSearchChatsArgsDAO,
    TelegramSearchMessagesArgsDAO,
    TelegramSendMessageArgsDAO,
    TelegramSentMessageDAO,
)
from src.connectors.adapters.telegram_tdlib.transport import (
    TdlibGlobalReceiver,
    TdlibNativeRuntimeRegistry,
    TdlibTransportProtocol,
)
from src.connectors.dao import (
    MAX_CONFIRMATION_PREVIEW_CHARS,
    ActionConfirmationPreviewDAO,
    ActiveConnectorSnapshotDAO,
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    AuthResultDAO,
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorTransportMode,
    ConfirmationPreviewContentSectionDAO,
    ConfirmationPreviewFieldDAO,
    PreparedActionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
    SessionLeaseTokenDAO,
    canonical_json_bytes,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorBusyError,
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorSecurityError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
    UnknownConnectorActionError,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.redactor import SecretRedactor
from src.connectors.repository import ConnectorMetadataRepository

CONNECTOR_ID: Final[str] = "telegram_tdlib"
PROVIDER_KEY: Final[str] = "telegram"
READ_SCOPE: Final[str] = "telegram.read"
SEND_SCOPE: Final[str] = "telegram.send"
_STAGED_CREDENTIAL_VERSION: Final[int] = 0
_STAGING_DIR_PREFIX: Final[str] = ".staging-"
_SESSION_SUBDIR_NAMES: Final[tuple[str, ...]] = ("db", "files")

TELEGRAM_TDLIB_DESCRIPTOR: Final[ConnectorDescriptorDAO] = ConnectorDescriptorDAO(
    connector_id=CONNECTOR_ID,
    display_name="Telegram",
    provider_key=PROVIDER_KEY,
    supported_auth_methods=(ConnectorAuthMethod.TDLIB_PHONE,),
    default_transport_mode=ConnectorTransportMode.NATIVE,
    default_scopes=(READ_SCOPE, SEND_SCOPE),
    is_experimental=False,
    uses_local_session_dir=True,
    required_config_keys=(API_ID_ENV_VAR, API_HASH_ENV_VAR),
)
_ACTION_ARGUMENT_MODELS: Final[dict[str, type[BaseModel]]] = {
    "telegram_list_chats": TelegramListChatsArgsDAO,
    "telegram_search_chats": TelegramSearchChatsArgsDAO,
    "telegram_get_chat_messages": TelegramGetChatMessagesArgsDAO,
    "telegram_search_messages": TelegramSearchMessagesArgsDAO,
    "telegram_send_message": TelegramSendMessageArgsDAO,
    "telegram_reply_message": TelegramReplyMessageArgsDAO,
}
_AUDIT_SUMMARY_MAX_CHARS: Final[int] = 512
_ACTION_DESCRIPTIONS: Final[dict[str, str]] = {
    "telegram_list_chats": "List chats in the connected Telegram account's main or archive chat list.",
    "telegram_search_chats": "Search the connected Telegram account's chats by title or username.",
    "telegram_get_chat_messages": "Read recent messages from one Telegram chat, newest first.",
    "telegram_search_messages": "Search messages in one Telegram chat or across all chats.",
    "telegram_send_message": "Send a text message from the connected Telegram account to a chat.",
    "telegram_reply_message": "Reply to a message in a Telegram chat from the connected account.",
}
_MUTATING_ACTION_IDS: Final[frozenset[str]] = frozenset({"telegram_send_message", "telegram_reply_message"})
TELEGRAM_ACTION_SPECS: Final[tuple[ConnectorActionSpecDAO, ...]] = tuple(
    ConnectorActionSpecDAO(
        action_id=action_id,
        description=_ACTION_DESCRIPTIONS[action_id],
        action_class=(
            ConnectorActionClass.MUTATING if action_id in _MUTATING_ACTION_IDS else ConnectorActionClass.READ
        ),
        required_scopes=(SEND_SCOPE,) if action_id in _MUTATING_ACTION_IDS else (READ_SCOPE,),
        requires_preparation_read=False,
        input_json_schema=argument_model.model_json_schema(),
    )
    for action_id, argument_model in _ACTION_ARGUMENT_MODELS.items()
)
_ACTION_SPECS_BY_ACTION_ID: Final[dict[str, ConnectorActionSpecDAO]] = {
    action_spec.action_id: action_spec for action_spec in TELEGRAM_ACTION_SPECS
}


class TelegramActionArgumentsProtocol(Protocol):
    """Argument DAO that describes itself in a confirmation preview."""

    def build_confirmation_preview_fields(self) -> tuple[ConfirmationPreviewFieldDAO, ...]:
        """Return the labelled target fields shown before confirmation."""
        ...


class TelegramSendArgumentsProtocol(TelegramActionArgumentsProtocol, Protocol):
    """Send or reply argument DAO that freezes its own v1.8.0 wire request."""

    text: str

    def build_send_message_request(self) -> dict[str, object]:
        """Return the exact ``sendMessage`` request."""
        ...

    def build_audit_summary(self) -> str:
        """Return the text-free audit summary."""
        ...


class TelegramSessionValidatorProtocol(Protocol):
    """Read-only check that a connection is still committed at a credential generation."""

    async def __call__(self, *, connection_id: str, credential_version: int) -> bool:
        """Return whether the connection row is connected at exactly this credential version."""
        ...


class StagedTelegramSessionDAO(BaseModel):
    """A closed, authenticated TDLib staging session and the key that encrypts it."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    session_key: str = Field(repr=False, description="64-char hex key encrypting the staged TDLib database.")
    telegram_user: dict[str, object] = Field(description="TDLib ``user`` returned by ``getMe``.")


class TelegramTdlibConnectorAdapter:
    """ConnectorAdapter for Telegram user accounts via pinned TDLib v1.8.0 (zero-argument inert ``__init__``).

    DATA FLOW: Authenticates inside the service-created staging directory and closes TDLib before
        returning; actions run on a warm live-session client cached per connection.
    LIFETIME: Warm clients hold their session lease until ``close`` (or a credential change) confirms
        ``authorizationStateClosed``; unconfirmed closes stay retained until a late Closed.
    """

    def __init__(
        self,
        *,
        transport: Optional[TdlibTransportProtocol] = None,
        lock_manager: Optional[ConnectorLockManager] = None,
        sessions_root: Optional[Path] = None,
        session_validator: Optional[TelegramSessionValidatorProtocol] = None,
        request_timeout_seconds: float = 30.0,
        close_timeout_seconds: float = 5.0,
    ) -> None:
        """Store optional collaborators without loading TDLib, reading env or touching files.

        Args:
            transport (Optional[TdlibTransportProtocol]): Test transport with its own receiver. Defaults
                to the process-global native runtime.
            lock_manager (Optional[ConnectorLockManager]): Session lease owner. Defaults to the
                connectors directory's ``locks/``.
            sessions_root (Optional[Path]): ``sessions/telegram`` root. Defaults to the connectors directory.
            session_validator (Optional[TelegramSessionValidatorProtocol]): Committed-row check. Defaults
                to a read-only ``connectors.db`` snapshot.
            request_timeout_seconds (float, optional): TDLib request bound. Defaults to 30.0.
            close_timeout_seconds (float, optional): ``authorizationStateClosed`` bound. Defaults to 5.0.
        """
        self._injected_transport: Optional[TdlibTransportProtocol] = transport
        self._injected_receiver: Optional[TdlibGlobalReceiver] = None
        self._lock_manager: Optional[ConnectorLockManager] = lock_manager
        self._sessions_root: Optional[Path] = sessions_root
        self._session_validator: Optional[TelegramSessionValidatorProtocol] = session_validator
        self._request_timeout_seconds: float = request_timeout_seconds
        self._close_timeout_seconds: float = close_timeout_seconds
        self._warm_clients_by_connection_id: dict[str, TdlibSessionClient] = {}
        self._connection_locks_by_connection_id: dict[str, asyncio.Lock] = {}
        self._unconfirmed_close_connection_ids: set[str] = set()

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Return the pure ``telegram_tdlib`` descriptor."""
        return TELEGRAM_TDLIB_DESCRIPTOR

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Return the four read and two confirmed send actions with generated argument schemas."""
        return TELEGRAM_ACTION_SPECS

    def active_session_lease(self, *, connection_id: str) -> Optional[SessionLeaseTokenDAO]:
        """Return the session lease a warm client of this adapter holds, for same-owner borrowing."""
        warm_client: Optional[TdlibSessionClient] = self._warm_clients_by_connection_id.get(connection_id)
        return warm_client.lease_token if warm_client is not None else None

    def is_close_confirmed(self, *, connection_id: str) -> bool:
        """Return whether no client for the connection still awaits a confirmed native close."""
        return not RETAINED_CLOSE_REGISTRY.is_retaining(connection_id=connection_id)

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Sign in inside the staging directory and close TDLib before returning the credential.

        WHO: ``ConnectorService.connect`` calls this after creating ``request.staging_session_dir``.
        WHEN: Before the service journals and promotes staging to the live session directory.
        DATA FLOW: A reconnect copies the live session into staging (the live directory is never
            mutated); a fresh connect or forced reauth generates a new 32-byte key.

        Args:
            request (AdapterAuthRequestDAO): Target connection, staging name, scopes and prior credential.
            callbacks (AuthCallbacksProtocol): Phone, code and 2FA prompt owner.

        Returns:
            AuthResultDAO: Masked label, ``getMe`` subject, ``session_key`` credential and user id config.

        Raises:
            ConnectorConfigError: Missing config/library, unsupported TDLib version or missing staging.
            ConnectorSecurityError: Unsafe paths or a missing/invalid key over an existing session.
            ConnectorBusyError: The session lease is held elsewhere, or close was not confirmed.
            ConnectorAuthError: Rejected credentials, unsupported states or identity mismatch.
            asyncio.CancelledError: Re-raised after TDLib close is confirmed or retained.
        """
        config: TelegramTdlibConfigDAO = TelegramTdlibConfigDAO.from_env()
        self._register_secrets(secret_values=(config.api_hash,))
        transport, receiver = self._get_runtime(config=config)
        staging_session_dir: Path = self._get_staging_session_dir(request=request)
        live_session_dir: Path = self._get_sessions_root() / request.target_connection_id
        await self._close_warm_client(connection_id=request.target_connection_id)
        copied_live_session_dir: Optional[Path] = self._find_live_session_dir_to_copy(
            request=request, live_session_dir=live_session_dir
        )
        session_key: str = (
            TdlibSessionKeyCodec.validate_session_key_hex(
                session_key=request.existing_credential.session_key if request.existing_credential else None
            )
            if copied_live_session_dir is not None
            else secrets.token_hex(32)
        )
        staged_session: StagedTelegramSessionDAO = await self._authenticate_staged_session(
            config=config,
            transport=transport,
            receiver=receiver,
            request=request,
            callbacks=callbacks,
            staging_session_dir=staging_session_dir,
            copied_live_session_dir=copied_live_session_dir,
            session_key=session_key,
        )
        return self._build_auth_result(request=request, staged_session=staged_session)

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Return the credential unchanged; TDLib user sessions have no OAuth expiry.

        Args:
            context (ConnectorExecutionContextDAO): Committed connection, binding and credential.

        Returns:
            RefreshResultDAO: The same credential with no expiry and unchanged scopes.
        """
        return RefreshResultDAO(credential=context.credential, expires_at=None, granted_scopes=None)

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Log the Telegram session out remotely, reusing a warm client or opening a cold one.

        WHO: ``ConnectorService`` teardown with ``revoke_remote=True``, holding the session lease and
            passing it as ``context.borrowed_session_lease``.

        Args:
            context (ConnectorExecutionContextDAO): Committed records plus the borrowed session lease.

        Raises:
            ConnectorTransportError: ``tdlib_remote_logout_failed``; remote logout is not claimed.
        """
        connection_id: str = context.connection.connection_id
        async with self._connection_lock_for(connection_id=connection_id):
            session_client: Optional[TdlibSessionClient] = self._warm_clients_by_connection_id.pop(
                connection_id, None
            )
            if session_client is None:
                session_client = await self._open_cold_client_for_logout(context=context)
            try:
                await session_client.log_out()
            except ConnectorBusyError:
                self._unconfirmed_close_connection_ids.add(connection_id)
                raise ConnectorTransportError("tdlib_remote_logout_failed") from None

    async def prepare_action(
        self, *, context: ConnectorExecutionContextDAO, action_id: str, arguments: Mapping[str, object]
    ) -> AdapterPreparedActionDAO:
        """Freeze validated arguments, the exact wire request and a confirmation preview with zero TDLib I/O.

        WHO: ``ConnectorService`` before Stage-B confirmation of a MUTATING or READ+CONFIRM action.

        Args:
            context (ConnectorExecutionContextDAO): Committed connection records (unused for I/O).
            action_id (str): Declared Telegram action.
            arguments (Mapping[str, object]): Raw tool arguments.

        Returns:
            AdapterPreparedActionDAO: Canonical arguments, wire request, preview and audit summary.

        Raises:
            UnknownConnectorActionError: The action is not declared.
            ConnectorConfigError: ``invalid_action_arguments``.
        """
        action_spec: ConnectorActionSpecDAO = self._get_action_spec(action_id=action_id)
        action_arguments: BaseModel = self._validate_action_arguments(
            action_id=action_id, arguments=arguments
        )
        canonical_arguments: dict[str, object] = action_arguments.model_dump(mode="json")
        is_mutating: bool = action_spec.action_class is ConnectorActionClass.MUTATING
        send_arguments: Optional[TelegramSendArgumentsProtocol] = (
            cast(TelegramSendArgumentsProtocol, action_arguments) if is_mutating else None
        )
        return AdapterPreparedActionDAO(
            connector_id=CONNECTOR_ID,
            action_id=action_id,
            canonical_arguments_json=canonical_json_bytes(value=canonical_arguments).decode("utf-8"),
            wire_plan_json=canonical_json_bytes(
                value=(
                    send_arguments.build_send_message_request()
                    if send_arguments is not None
                    else {"action_id": action_id, "arguments": canonical_arguments}
                )
            ).decode("utf-8"),
            confirmation_preview=self._build_confirmation_preview(
                action_spec=action_spec,
                target_fields=cast(
                    TelegramActionArgumentsProtocol, action_arguments
                ).build_confirmation_preview_fields(),
                message_text=send_arguments.text if send_arguments is not None else None,
            ),
            audit_summary_redacted=(
                send_arguments.build_audit_summary()
                if send_arguments is not None
                else action_spec.description
            )[:_AUDIT_SUMMARY_MAX_CHARS],
        )

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Run a READ (raw or prepared arguments) or transmit a prepared send on a warm Ready session.

        WHO: ``ConnectorService.execute_action`` after permission, confirmation and admission.
        DATA FLOW: Arguments are validated before any TDLib I/O; a prepared send transmits its frozen
            ``wire_plan_json`` verbatim and is never retried.

        Args:
            context (ConnectorExecutionContextDAO): Committed connection, binding and credential.
            action_id (str): Declared Telegram action.
            arguments (Optional[Mapping[str, object]]): READ+ALLOW raw arguments. Defaults to ``None``.
            prepared_action (Optional[PreparedActionDAO]): Confirmed prepared action. Defaults to ``None``.

        Returns:
            ConnectorActionResultDAO: Read data, or the server-accepted send with final ids.

        Raises:
            UnknownConnectorActionError: The action is not declared.
            ConnectorConfigError: Dispatch-contract violation or ``invalid_action_arguments``.
            ConnectorBusyError: Another owner holds the session lease.
            ConnectorStaleAuthorizationError: The connection changed before the session opened.
            ConnectorReauthRequiredError: The session needs interactive sign-in (nothing was sent).
            ConnectorTransportError: TDLib failed a read or definitely rejected a send.
            TdlibUncertainSendError: A transmitted send has no terminal outcome.
        """
        action_spec: ConnectorActionSpecDAO = self._get_action_spec(action_id=action_id)
        PreparedActionDAO.validate_dispatch_contract(
            action_class=action_spec.action_class, arguments=arguments, prepared_action=prepared_action
        )
        if prepared_action is not None and prepared_action.action_id != action_id:
            raise ConnectorConfigError("prepared_action_mismatch")
        action_arguments: BaseModel = self._validate_action_arguments(
            action_id=action_id,
            arguments=(
                json.loads(prepared_action.canonical_arguments_json) if prepared_action else arguments or {}
            ),
        )
        session_client: TdlibSessionClient = await self._get_ready_session_client(context=context)
        if prepared_action is not None and action_spec.action_class is ConnectorActionClass.MUTATING:
            return await self._send_prepared_message(
                session_client=session_client, action_id=action_id, prepared_action=prepared_action
            )
        read_result: TelegramReadResultDAO = await self._read_with_session_client(
            session_client=session_client, action_id=action_id, action_arguments=action_arguments
        )
        return ConnectorActionResultDAO(
            connector_id=CONNECTOR_ID,
            action_id=action_id,
            summary=read_result.summary,
            data=read_result.data,
            warnings=read_result.warnings,
        )

    async def close(self) -> None:
        """Close every warm client before local cleanup, reporting any unconfirmed native close.

        WHO: ``ConnectorService`` teardown and process shutdown.

        Raises:
            ConnectorBusyError: ``native_close_timeout`` while a client of this adapter is retained.
            asyncio.CancelledError: Re-raised after every warm client's close outcome is recorded.
        """
        was_cancelled: bool = False
        for connection_id in tuple(self._warm_clients_by_connection_id):
            session_client: TdlibSessionClient = self._warm_clients_by_connection_id.pop(connection_id)
            try:
                await self._close_session_client(session_client=session_client)
            except ConnectorBusyError:
                continue
            except asyncio.CancelledError:
                was_cancelled = True
        if was_cancelled:
            raise asyncio.CancelledError
        if any(
            not self.is_close_confirmed(connection_id=connection_id)
            for connection_id in self._unconfirmed_close_connection_ids
        ):
            raise ConnectorBusyError("native_close_timeout", native_close_confirmed=False)
        self._unconfirmed_close_connection_ids.clear()

    def _get_action_spec(self, *, action_id: str) -> ConnectorActionSpecDAO:
        """Return the declared action, or reject an unknown one.

        Raises:
            UnknownConnectorActionError: ``unknown_connector_action``.
        """
        action_spec: Optional[ConnectorActionSpecDAO] = _ACTION_SPECS_BY_ACTION_ID.get(action_id)
        if action_spec is None:
            raise UnknownConnectorActionError("unknown_connector_action")
        return action_spec

    @staticmethod
    def _validate_action_arguments(*, action_id: str, arguments: Mapping[str, object]) -> BaseModel:
        """Validate arguments with the action's strict DAO, never echoing rejected values.

        Raises:
            ConnectorConfigError: ``invalid_action_arguments``.
        """
        try:
            return _ACTION_ARGUMENT_MODELS[action_id].model_validate(dict(arguments))
        except pydantic.ValidationError:
            raise ConnectorConfigError("invalid_action_arguments") from None

    @staticmethod
    def _build_confirmation_preview(
        *,
        action_spec: ConnectorActionSpecDAO,
        target_fields: tuple[ConfirmationPreviewFieldDAO, ...],
        message_text: Optional[str],
    ) -> ActionConfirmationPreviewDAO:
        """Build the bounded preview: target fields plus, for sends, the full message text."""
        content_sections: tuple[ConfirmationPreviewContentSectionDAO, ...] = (
            (
                ConfirmationPreviewContentSectionDAO(
                    title="Message",
                    content=message_text,
                    content_format="plain",
                    char_count=len(message_text),
                    byte_count=len(message_text.encode("utf-8")),
                    content_sha256=hashlib.sha256(message_text.encode("utf-8")).hexdigest(),
                ),
            )
            if message_text is not None
            else ()
        )
        preview_texts: list[str] = [action_spec.description]
        preview_texts += [f"{target_field.label}{target_field.value}" for target_field in target_fields]
        preview_texts += [f"{section.title}{section.content}" for section in content_sections]
        total_chars: int = sum(len(preview_text) for preview_text in preview_texts)
        return ActionConfirmationPreviewDAO(
            headline=action_spec.description,
            target_fields=target_fields,
            content_sections=content_sections,
            total_chars=total_chars,
            total_bytes=sum(len(preview_text.encode("utf-8")) for preview_text in preview_texts),
            is_oversized=total_chars > MAX_CONFIRMATION_PREVIEW_CHARS,
        )

    async def _get_ready_session_client(self, *, context: ConnectorExecutionContextDAO) -> TdlibSessionClient:
        """Return the warm Ready client, reopening it after auth loss or a credential version change."""
        connection_id: str = context.connection.connection_id
        async with self._connection_lock_for(connection_id=connection_id):
            warm_client: Optional[TdlibSessionClient] = self._warm_clients_by_connection_id.get(connection_id)
            if warm_client is not None and warm_client.is_ready_for(
                credential_version=context.credential.credential_version
            ):
                return warm_client
            if warm_client is not None:
                self._warm_clients_by_connection_id.pop(connection_id)
                await self._close_session_client(session_client=warm_client)
            session_client: TdlibSessionClient = await self._open_live_session_client(
                context=context, borrowed_lease=None, is_admission_revalidated=True
            )
            self._warm_clients_by_connection_id[connection_id] = session_client
            return session_client

    @staticmethod
    async def _read_with_session_client(
        *, session_client: TdlibSessionClient, action_id: str, action_arguments: BaseModel
    ) -> TelegramReadResultDAO:
        """Run one read action on the client; the argument model was selected by ``action_id``."""
        read_operations: dict[str, Callable[[], Awaitable[TelegramReadResultDAO]]] = {
            "telegram_list_chats": lambda: session_client.list_chats(
                list_chats_args=cast(TelegramListChatsArgsDAO, action_arguments)
            ),
            "telegram_search_chats": lambda: session_client.search_chats(
                search_chats_args=cast(TelegramSearchChatsArgsDAO, action_arguments)
            ),
            "telegram_get_chat_messages": lambda: session_client.get_chat_messages(
                get_chat_messages_args=cast(TelegramGetChatMessagesArgsDAO, action_arguments)
            ),
            "telegram_search_messages": lambda: session_client.search_messages(
                search_messages_args=cast(TelegramSearchMessagesArgsDAO, action_arguments)
            ),
        }
        return await read_operations[action_id]()

    @staticmethod
    async def _send_prepared_message(
        *, session_client: TdlibSessionClient, action_id: str, prepared_action: PreparedActionDAO
    ) -> ConnectorActionResultDAO:
        """Transmit the confirmed wire request once and report only the final server message id."""
        reconciliation_ids: dict[str, str] = {}
        sent_message: TelegramSentMessageDAO = await session_client.send_message_and_await_terminal(
            wire_payload=json.loads(prepared_action.wire_plan_json), reconciliation_ids=reconciliation_ids
        )
        return ConnectorActionResultDAO(
            connector_id=CONNECTOR_ID,
            action_id=action_id,
            summary=f"Telegram accepted message {sent_message.message_id} in chat {sent_message.chat_id}.",
            data=sent_message.model_dump(mode="json"),
            write_outcome="succeeded",
            reconciliation_ids={
                "chat_id": str(sent_message.chat_id),
                "message_id": str(sent_message.message_id),
            },
        )

    def _get_runtime(
        self, *, config: TelegramTdlibConfigDAO
    ) -> tuple[TdlibTransportProtocol, TdlibGlobalReceiver]:
        """Return the injected transport with its own receiver, or the process-global native runtime."""
        if self._injected_transport is None:
            return TdlibNativeRuntimeRegistry.acquire(library_path=config.library_path)
        if self._injected_receiver is None:
            self._injected_receiver = TdlibGlobalReceiver(transport=self._injected_transport)
        return self._injected_transport, self._injected_receiver

    def _get_connectors_dir(self) -> Path:
        """Return the connectors directory resolved exactly as the connector repository resolves it."""
        return ConnectorMetadataRepository(connectors_dir=None).connectors_dir

    def _get_sessions_root(self) -> Path:
        """Return ``<connectors>/sessions/telegram`` without creating it."""
        return self._sessions_root or self._get_connectors_dir() / "sessions" / PROVIDER_KEY

    def _get_lock_manager(self) -> ConnectorLockManager:
        """Return the session lease owner, assembling the default one on first use."""
        if self._lock_manager is None:
            self._lock_manager = ConnectorLockManager(locks_dir=self._get_connectors_dir() / "locks")
        return self._lock_manager

    def _connection_lock_for(self, *, connection_id: str) -> asyncio.Lock:
        """Return the in-process lock serializing warm-client changes for one connection."""
        connection_lock: Optional[asyncio.Lock] = self._connection_locks_by_connection_id.get(connection_id)
        if connection_lock is None:
            connection_lock = asyncio.Lock()
            self._connection_locks_by_connection_id[connection_id] = connection_lock
        return connection_lock

    def _get_staging_session_dir(self, *, request: AdapterAuthRequestDAO) -> Path:
        """Return the service-created staging directory after validating its name and permissions.

        Raises:
            ConnectorConfigError: ``missing_staging_session_dir``.
            ConnectorSecurityError: The name escapes the sessions root or the directory is unsafe.
        """
        staging_dir_name: Optional[str] = request.staging_session_dir
        if staging_dir_name is None:
            raise ConnectorConfigError("missing_staging_session_dir")
        if Path(staging_dir_name).name != staging_dir_name or not staging_dir_name.startswith(
            _STAGING_DIR_PREFIX
        ):
            raise ConnectorSecurityError("session_path_outside_root")
        staging_session_dir: Path = self._get_sessions_root() / staging_dir_name
        self._ensure_private_session_dir(session_dir=staging_session_dir)
        return staging_session_dir

    def _ensure_private_session_dir(self, *, session_dir: Path) -> None:
        """Require an existing real ``0700`` directory resolving strictly inside the sessions root.

        Raises:
            ConnectorSecurityError: ``session_path_outside_root`` for symlinks, traversal or a missing
                directory; ``insecure_session_dir_permissions`` for group/world access.
        """
        sessions_root: Path = self._get_sessions_root()
        if session_dir.is_symlink() or not session_dir.is_dir():
            raise ConnectorSecurityError("session_path_outside_root")
        resolved_sessions_root: Path = sessions_root.resolve(strict=True)
        if not session_dir.resolve(strict=True).is_relative_to(resolved_sessions_root):
            raise ConnectorSecurityError("session_path_outside_root")
        if stat.S_IMODE(session_dir.lstat().st_mode) & 0o077:
            raise ConnectorSecurityError("insecure_session_dir_permissions")

    def _find_live_session_dir_to_copy(
        self, *, request: AdapterAuthRequestDAO, live_session_dir: Path
    ) -> Optional[Path]:
        """Return the live session directory a non-forced reconnect must copy, if one exists.

        Raises:
            ConnectorSecurityError: ``missing_tdlib_session_key`` when a live session has no stored key.
        """
        if request.existing_connection_id is None or request.force_reauth:
            return None
        if not os.path.lexists(live_session_dir):
            return None
        self._ensure_private_session_dir(session_dir=live_session_dir)
        if request.existing_credential is None or request.existing_credential.session_key is None:
            raise ConnectorSecurityError("missing_tdlib_session_key")
        return live_session_dir

    async def _authenticate_staged_session(
        self,
        *,
        config: TelegramTdlibConfigDAO,
        transport: TdlibTransportProtocol,
        receiver: TdlibGlobalReceiver,
        request: AdapterAuthRequestDAO,
        callbacks: AuthCallbacksProtocol,
        staging_session_dir: Path,
        copied_live_session_dir: Optional[Path],
        session_key: str,
    ) -> StagedTelegramSessionDAO:
        """Authenticate the staged session; a remotely revoked copy is wiped and replaced with a fresh key."""
        try:
            return await self._authenticate_staged_session_client(
                session_client=self._build_session_client(
                    config=config,
                    transport=transport,
                    receiver=receiver,
                    connection_id=request.target_connection_id,
                    session_dir=staging_session_dir,
                    session_key=session_key,
                    credential_version=_STAGED_CREDENTIAL_VERSION,
                    borrowed_lease=None,
                ),
                callbacks=callbacks,
                staging_session_dir=staging_session_dir,
                copied_live_session_dir=copied_live_session_dir,
            )
        except TdlibCopiedSessionLoggedOutError:
            self._delete_staged_session_files(staging_session_dir=staging_session_dir)
        return await self._authenticate_staged_session_client(
            session_client=self._build_session_client(
                config=config,
                transport=transport,
                receiver=receiver,
                connection_id=request.target_connection_id,
                session_dir=staging_session_dir,
                session_key=secrets.token_hex(32),
                credential_version=_STAGED_CREDENTIAL_VERSION,
                borrowed_lease=None,
            ),
            callbacks=callbacks,
            staging_session_dir=staging_session_dir,
            copied_live_session_dir=None,
        )

    async def _authenticate_staged_session_client(
        self,
        *,
        session_client: TdlibSessionClient,
        callbacks: AuthCallbacksProtocol,
        staging_session_dir: Path,
        copied_live_session_dir: Optional[Path],
    ) -> StagedTelegramSessionDAO:
        """Lease, version-check, populate staging, sign in, and close one staged client."""
        try:
            await session_client.acquire_session_lease()
            await session_client.open_and_verify_version()
            self._create_staged_session_files(
                staging_session_dir=staging_session_dir, copied_live_session_dir=copied_live_session_dir
            )
            telegram_user: dict[str, object] = await session_client.authenticate_interactive(
                callbacks=callbacks, expect_encrypted_existing=copied_live_session_dir is not None
            )
        except BaseException as error:
            await self._close_session_client_after_failure(session_client=session_client, error=error)
        await self._close_session_client(session_client=session_client)
        return StagedTelegramSessionDAO(session_key=session_client.session_key, telegram_user=telegram_user)

    def _create_staged_session_files(
        self, *, staging_session_dir: Path, copied_live_session_dir: Optional[Path]
    ) -> None:
        """Copy a validated live session into staging, or create empty private ``db/`` and ``files/``.

        Raises:
            ConnectorSecurityError: The live session contains a symlink.
        """
        for session_subdir_name in _SESSION_SUBDIR_NAMES:
            staged_subdir: Path = staging_session_dir / session_subdir_name
            live_subdir: Optional[Path] = (
                copied_live_session_dir / session_subdir_name if copied_live_session_dir is not None else None
            )
            if live_subdir is not None and live_subdir.is_dir():
                self._ensure_session_tree_free_of_symlinks(session_tree=live_subdir)
                shutil.copytree(live_subdir, staged_subdir)
            else:
                staged_subdir.mkdir(mode=0o700, exist_ok=True)
            os.chmod(staged_subdir, mode=0o700, follow_symlinks=False)

    @staticmethod
    def _ensure_session_tree_free_of_symlinks(*, session_tree: Path) -> None:
        """Reject a session tree that is or contains a symlink before copying it."""
        if session_tree.is_symlink() or any(
            session_path.is_symlink() for session_path in session_tree.rglob("*")
        ):
            raise ConnectorSecurityError("session_path_outside_root")

    @staticmethod
    def _delete_staged_session_files(*, staging_session_dir: Path) -> None:
        """Delete a revoked copied session's ``db/`` and ``files/`` after its client confirmed Closed."""
        for session_subdir_name in _SESSION_SUBDIR_NAMES:
            shutil.rmtree(staging_session_dir / session_subdir_name, ignore_errors=True)

    def _build_session_client(
        self,
        *,
        config: TelegramTdlibConfigDAO,
        transport: TdlibTransportProtocol,
        receiver: TdlibGlobalReceiver,
        connection_id: str,
        session_dir: Path,
        session_key: str,
        credential_version: int,
        borrowed_lease: Optional[SessionLeaseTokenDAO],
    ) -> TdlibSessionClient:
        """Register the key's raw and derived forms for redaction, then build an unopened client."""
        self._register_secrets(
            secret_values=(
                session_key,
                TdlibSessionKeyCodec.encode_tdlib_db_key_base64(session_key=session_key),
            )
        )
        return TdlibSessionClient(
            transport=transport,
            receiver=receiver,
            lock_manager=self._get_lock_manager(),
            connection_id=connection_id,
            session_dir=session_dir,
            session_key=session_key,
            credential_version=credential_version,
            config=config,
            borrowed_lease=borrowed_lease,
            request_timeout_seconds=self._request_timeout_seconds,
            close_timeout_seconds=self._close_timeout_seconds,
        )

    async def _open_cold_client_for_logout(
        self, *, context: ConnectorExecutionContextDAO
    ) -> TdlibSessionClient:
        """Open the live session under the teardown's borrowed lease, ready for ``logOut``.

        Raises:
            ConnectorTransportError: ``tdlib_remote_logout_failed`` when the session cannot reach Ready.
        """
        try:
            return await self._open_live_session_client(
                context=context, borrowed_lease=context.borrowed_session_lease, is_admission_revalidated=False
            )
        except (ConnectorReauthRequiredError, ConnectorStaleAuthorizationError):
            raise ConnectorTransportError("tdlib_remote_logout_failed") from None

    async def _open_live_session_client(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        borrowed_lease: Optional[SessionLeaseTokenDAO],
        is_admission_revalidated: bool,
    ) -> TdlibSessionClient:
        """Lease, revalidate and open the live session to Ready without prompting.

        WHEN: The live directory and (for admission) the committed row are rechecked under the session
            lease, before TDLib opens anything; a missing directory is never recreated.

        Raises:
            ConnectorSecurityError: Invalid stored key or unsafe live directory.
            ConnectorBusyError: Another owner holds the session lease.
            ConnectorStaleAuthorizationError: The connection was deleted or superseded.
            ConnectorReauthRequiredError: TDLib needs interactive sign-in.
        """
        connection_id: str = context.connection.connection_id
        session_key: str = TdlibSessionKeyCodec.validate_session_key_hex(
            session_key=context.credential.session_key
        )
        config: TelegramTdlibConfigDAO = TelegramTdlibConfigDAO.from_env()
        self._register_secrets(secret_values=(config.api_hash,))
        transport, receiver = self._get_runtime(config=config)
        live_session_dir: Path = self._get_sessions_root() / connection_id
        session_client: TdlibSessionClient = self._build_session_client(
            config=config,
            transport=transport,
            receiver=receiver,
            connection_id=connection_id,
            session_dir=live_session_dir,
            session_key=session_key,
            credential_version=context.credential.credential_version,
            borrowed_lease=borrowed_lease,
        )
        try:
            await session_client.acquire_session_lease()
            self._ensure_live_session_dir_present(live_session_dir=live_session_dir)
            if is_admission_revalidated:
                await self._ensure_connection_still_committed(context=context)
            await session_client.open_and_verify_version()
            await session_client.ensure_ready_non_interactive()
        except BaseException as error:
            await self._close_session_client_after_failure(session_client=session_client, error=error)
        return session_client

    def _ensure_live_session_dir_present(self, *, live_session_dir: Path) -> None:
        """Require the committed live session directory and its database to still exist.

        Raises:
            ConnectorStaleAuthorizationError: Teardown already removed the live session.
        """
        if not os.path.lexists(live_session_dir) or not os.path.lexists(live_session_dir / "db"):
            raise ConnectorStaleAuthorizationError("connection_changed_before_session_open")
        self._ensure_private_session_dir(session_dir=live_session_dir)
        self._ensure_private_session_dir(session_dir=live_session_dir / "db")

    async def _ensure_connection_still_committed(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Require the connection row to still be connected at the context's credential version.

        Raises:
            ConnectorStaleAuthorizationError: ``connection_changed_before_session_open``.
        """
        session_validator: TelegramSessionValidatorProtocol = (
            self._session_validator or self._is_connection_committed
        )
        if not await session_validator(
            connection_id=context.connection.connection_id,
            credential_version=context.credential.credential_version,
        ):
            raise ConnectorStaleAuthorizationError("connection_changed_before_session_open")

    async def _is_connection_committed(self, *, connection_id: str, credential_version: int) -> bool:
        """Read a no-create snapshot of active bindings and compare the committed credential version."""
        repository: ConnectorMetadataRepository = ConnectorMetadataRepository(
            connectors_dir=self._get_sessions_root().parent.parent
        )
        active_snapshot: ActiveConnectorSnapshotDAO = await asyncio.to_thread(
            repository.read_active_snapshot_sync
        )
        return any(
            active_binding.connection.connection_id == connection_id
            and active_binding.connection.credential_version == credential_version
            for active_binding in active_snapshot.bindings
        )

    async def _close_warm_client(self, *, connection_id: str) -> None:
        """Close and forget this adapter's warm client for a connection, if any."""
        async with self._connection_lock_for(connection_id=connection_id):
            warm_client: Optional[TdlibSessionClient] = self._warm_clients_by_connection_id.pop(
                connection_id, None
            )
            if warm_client is not None:
                await self._close_session_client(session_client=warm_client)

    async def _close_session_client(self, *, session_client: TdlibSessionClient) -> None:
        """Close one client, remembering connections whose native close stayed unconfirmed.

        Raises:
            ConnectorBusyError: ``native_close_timeout`` with ``native_close_confirmed=False``.
            asyncio.CancelledError: Re-raised after the close outcome is recorded.
        """
        try:
            await session_client.close()
        except (ConnectorBusyError, asyncio.CancelledError):
            if not self.is_close_confirmed(connection_id=session_client.connection_id):
                self._unconfirmed_close_connection_ids.add(session_client.connection_id)
            raise

    async def _close_session_client_after_failure(
        self, *, session_client: TdlibSessionClient, error: BaseException
    ) -> NoReturn:
        """Close a client after a failure and re-raise; an unconfirmed close replaces non-cancel errors.

        Raises:
            ConnectorBusyError: The close was not confirmed and ``error`` is not a cancellation.
            BaseException: ``error`` itself once the close outcome is recorded.
        """
        try:
            await self._close_session_client(session_client=session_client)
        except ConnectorBusyError as close_error:
            if isinstance(error, asyncio.CancelledError):
                raise error from None
            raise close_error from None
        raise error

    @staticmethod
    def _register_secrets(*, secret_values: tuple[str, ...]) -> None:
        """Register secrets with the operation's active redactor before any TDLib call."""
        active_redactor: Optional[SecretRedactor] = SecretRedactor.active()
        if active_redactor is None:
            return
        for secret_value in secret_values:
            active_redactor.register_secret(value=secret_value)

    def _build_auth_result(
        self, *, request: AdapterAuthRequestDAO, staged_session: StagedTelegramSessionDAO
    ) -> AuthResultDAO:
        """Bind the signed-in Telegram user to the connection, rejecting a different account.

        Raises:
            ConnectorAuthError: ``account_identity_mismatch`` for a different ``getMe.id``.
        """
        telegram_user_id: int = int(str(staged_session.telegram_user["id"]))
        account_subject: str = str(telegram_user_id)
        if (
            request.expected_account_subject is not None
            and account_subject != request.expected_account_subject
        ):
            raise ConnectorAuthError("account_identity_mismatch")
        return AuthResultDAO(
            account_label=self._build_account_label(telegram_user=staged_session.telegram_user),
            account_subject=account_subject,
            auth_method=ConnectorAuthMethod.TDLIB_PHONE,
            transport_mode=ConnectorTransportMode.NATIVE,
            granted_scopes=request.requested_scopes,
            expires_at=None,
            credential=ProviderCredentialDAO(session_key=staged_session.session_key),
            config={"telegram_user_id": telegram_user_id},
        )

    @staticmethod
    def _build_account_label(*, telegram_user: Mapping[str, object]) -> str:
        """Build ``@username (+1***4567)``: country-code lead digit and last four digits only."""
        username: object = telegram_user.get("username")
        display_name: str = (
            f"@{username}" if username else str(telegram_user.get("first_name") or "Telegram account")
        )
        phone_digits: str = "".join(
            digit for digit in str(telegram_user.get("phone_number", "")) if digit.isdigit()
        )
        if len(phone_digits) < 5:
            return display_name
        return f"{display_name} (+{phone_digits[0]}***{phone_digits[-4:]})"
