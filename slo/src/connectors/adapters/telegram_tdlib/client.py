"""Pinned TDLib v1.8.0 session client: lease, version gate, auth states, reads, sends and verified close."""

from __future__ import annotations

import asyncio
import json
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Final, Optional
from uuid import uuid4

from src.connectors.adapters.telegram_tdlib.config import TdlibSessionKeyCodec, TelegramTdlibConfigDAO
from src.connectors.adapters.telegram_tdlib.dao import (
    TdlibAuthStateDAO,
    TelegramChatSummaryDAO,
    TelegramGetChatMessagesArgsDAO,
    TelegramGetMessagesResultDAO,
    TelegramListChatsArgsDAO,
    TelegramListChatsResultDAO,
    TelegramMessageItemDAO,
    TelegramReadResultDAO,
    TelegramSearchChatsArgsDAO,
    TelegramSearchChatsResultDAO,
    TelegramSearchMessagesArgsDAO,
    TelegramSearchMessagesResultDAO,
    TelegramSentMessageDAO,
)
from src.connectors.adapters.telegram_tdlib.transport import (
    PINNED_TDLIB_VERSION,
    TdlibGlobalReceiver,
    TdlibTransportProtocol,
)
from src.connectors.dao import SessionLeaseTokenDAO
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorBusyError,
    ConnectorConfigError,
    ConnectorError,
    ConnectorReauthRequiredError,
    ConnectorSecurityError,
    ConnectorTransportError,
    ConnectorUncertainWriteError,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.redactor import SecretRedactor

DEFAULT_REQUEST_TIMEOUT_SECONDS: Final[float] = 30.0
DEFAULT_CLOSE_TIMEOUT_SECONDS: Final[float] = 5.0
MAX_AUTH_STATE_TRANSITIONS: Final[int] = 12
MAX_LOAD_CHATS_ITERATIONS: Final[int] = 20
MAX_EARLY_SEND_OUTCOMES: Final[int] = 256
MAX_ABANDONED_TEMP_IDS: Final[int] = 512
MAX_TDLIB_PAGE_LIMIT: Final[int] = 100
PARTIAL_CHAT_LIST_WARNING: Final[str] = (
    "Telegram chat list load reached bounded page ceiling; results may be incomplete."
)
_APPLICATION_VERSION: Final[str] = "1.0"
_READY: Final[str] = "authorizationStateReady"
_CLOSED: Final[str] = "authorizationStateClosed"
_WAIT_PHONE_NUMBER: Final[str] = "authorizationStateWaitPhoneNumber"
_PHONE_NUMBER_RE: Final[re.Pattern[str]] = re.compile(r"^\+[1-9]\d{6,14}$")
_UNSUPPORTED_AUTH_STATE_ERROR_CODES: Final[dict[str, str]] = {
    "authorizationStateWaitOtherDeviceConfirmation": "unsupported_auth_state_other_device",
    "authorizationStateWaitRegistration": "unregistered_phone_number",
    "authorizationStateLoggingOut": "session_closed_during_auth",
    "authorizationStateClosing": "session_closed_during_auth",
    _CLOSED: "session_closed_during_auth",
}
_AUTH_ERROR_CODES_BY_TDLIB_MESSAGE: Final[dict[str, str]] = {
    "PHONE_NUMBER_INVALID": "phone_number_invalid",
    "PHONE_CODE_INVALID": "phone_code_invalid",
    "PHONE_CODE_EXPIRED": "phone_code_expired",
    "PASSWORD_HASH_INVALID": "password_hash_invalid",
}
_UNCERTAIN_SEND_ERROR_CODES: Final[dict[str, str]] = {
    "tdlib_request_timeout": "tdlib_send_timeout",
    "tdlib_send_timeout": "tdlib_send_timeout",
    "tdlib_authorization_lost": "tdlib_auth_lost_after_send",
    "tdlib_receiver_failed": "tdlib_receiver_failed_after_send",
    "tdlib_client_closed": "tdlib_client_closed_after_send",
}
_CHAT_LIST_TYPES: Final[dict[str, str]] = {"main": "chatListMain", "archive": "chatListArchive"}
_SEND_TERMINAL_UPDATE_TYPES: Final[frozenset[str]] = frozenset(
    {"updateMessageSendSucceeded", "updateMessageSendFailed", "updateDeleteMessages"}
)

TemporaryMessageKey = tuple[int, int]


class TdlibRequestError(ConnectorTransportError):
    """Raise when TDLib answers a request with an explicit ``error`` object."""

    __slots__ = ("tdlib_error_code", "tdlib_error_message")

    def __init__(
        self,
        error_code: Optional[str] = None,
        *,
        native_close_confirmed: bool = True,
        tdlib_error_code: int = 0,
        tdlib_error_message: str = "",
    ) -> None:
        """Keep TDLib's code and message as attributes; ``str()`` carries only the safe code.

        Args:
            error_code (Optional[str]): Safe code. Defaults to ``tdlib_error_<tdlib_error_code>``.
            native_close_confirmed (bool): Native close certainty. Defaults to ``True``.
            tdlib_error_code (int): TDLib error code. Defaults to 0.
            tdlib_error_message (str): TDLib error message; may echo request values, never printed.
        """
        super().__init__(
            error_code or f"tdlib_error_{tdlib_error_code}", native_close_confirmed=native_close_confirmed
        )
        self.tdlib_error_code: int = tdlib_error_code
        self.tdlib_error_message: str = tdlib_error_message


class TdlibUncertainSendError(ConnectorUncertainWriteError):
    """Raise when a transmitted ``sendMessage`` has no terminal server outcome."""

    __slots__ = ("reconciliation_ids",)

    def __init__(
        self,
        error_code: Optional[str] = None,
        *,
        native_close_confirmed: bool = True,
        reconciliation_ids: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Carry the provider ids an operator needs to reconcile the uncertain send.

        Args:
            error_code (Optional[str]): Safe uncertainty code. Defaults to ``None``.
            native_close_confirmed (bool): Native close certainty. Defaults to ``True``.
            reconciliation_ids (Optional[Mapping[str, str]]): ``chat_id`` and, when known,
                ``temporary_message_id``. Defaults to ``None``.
        """
        super().__init__(error_code, native_close_confirmed=native_close_confirmed)
        self.reconciliation_ids: dict[str, str] = dict(reconciliation_ids or {})


class TdlibCopiedSessionLoggedOutError(ConnectorAuthError):
    """Raise when a copied existing session asks for a phone number because it was revoked remotely."""

    __slots__ = ()


class _HeldSessionLease:
    """Hold one connection's exclusive session lease in its own task until released.

    WHY: ``ConnectorLockManager.session_lease`` is a context manager whose lock-order bookkeeping
        lives in contextvars. Entering and exiting it inside one dedicated task lets the lease outlive
        the caller's task (a warm client) without leaking a held lock rank into the caller's context.
    LIFETIME: Acquired when a client opens; released after verified ``authorizationStateClosed``.
    """

    def __init__(self, *, lock_manager: ConnectorLockManager, connection_id: str) -> None:
        """Prepare an unacquired lease holder."""
        self._lock_manager: ConnectorLockManager = lock_manager
        self._connection_id: str = connection_id
        self._release_requested: asyncio.Event = asyncio.Event()
        self._lease_token_future: asyncio.Future[SessionLeaseTokenDAO] = (
            asyncio.get_running_loop().create_future()
        )
        self._holder_task: Optional[asyncio.Task[None]] = None

    @property
    def lease_token(self) -> SessionLeaseTokenDAO:
        """Return the held lease token."""
        return self._lease_token_future.result()

    async def acquire(self) -> None:
        """Acquire the lease without queueing behind another owner.

        The lock manager bounds the wait: slow start-up is tolerated, another owner is not.

        Raises:
            ConnectorBusyError: Another owner holds ``<connection_id>.session.lock``.
        """
        self._holder_task = asyncio.create_task(self._hold_session_lease_until_released())
        try:
            await asyncio.shield(self._lease_token_future)
        except BaseException:
            await self.release()
            raise

    async def release(self) -> None:
        """Release the lease (or abandon a pending acquisition) and wait until the flock is settled."""
        if self._holder_task is None:
            return
        self._release_requested.set()
        if not self._lease_token_future.done():
            self._holder_task.cancel()
        await asyncio.gather(self._holder_task, return_exceptions=True)
        self._holder_task = None

    async def _hold_session_lease_until_released(self) -> None:
        """Enter the session lease, publish its token or acquisition failure, and exit only on release."""
        try:
            async with self._lock_manager.session_lease(connection_id=self._connection_id) as session_lease:
                self._lease_token_future.set_result(session_lease)
                await self._release_requested.wait()
        except Exception as error:
            if self._lease_token_future.done():
                raise
            self._lease_token_future.set_exception(error)


class _RetainedCloseRegistry:
    """Keep clients whose close was not confirmed alive until a late ``authorizationStateClosed``.

    LIFETIME: A retained client keeps its receiver registration and session lease; a late Closed
        releases both. If the process exits first, the OS releases the flock.
    """

    def __init__(self) -> None:
        """Create an empty registry."""
        self._clients_by_connection_id: dict[str, set["TdlibSessionClient"]] = {}
        self._late_close_tasks: set[asyncio.Task[None]] = set()

    def retain(self, *, connection_id: str, session_client: "TdlibSessionClient") -> None:
        """Retain a client whose native close timed out."""
        self._clients_by_connection_id.setdefault(connection_id, set()).add(session_client)

    def release(self, *, connection_id: str, session_client: "TdlibSessionClient") -> None:
        """Forget a client whose late close is now confirmed."""
        retained_clients: set[TdlibSessionClient] = self._clients_by_connection_id.get(connection_id, set())
        retained_clients.discard(session_client)
        if not retained_clients:
            self._clients_by_connection_id.pop(connection_id, None)

    def is_retaining(self, *, connection_id: str) -> bool:
        """Return whether any client for the connection still awaits confirmed close."""
        return bool(self._clients_by_connection_id.get(connection_id))

    def track_late_close(self, *, late_close_task: asyncio.Task[None]) -> None:
        """Keep a late-close cleanup task referenced until it finishes."""
        self._late_close_tasks.add(late_close_task)
        late_close_task.add_done_callback(self._late_close_tasks.discard)


RETAINED_CLOSE_REGISTRY: Final[_RetainedCloseRegistry] = _RetainedCloseRegistry()


async def _await_task_despite_cancellation(*, task: asyncio.Task[None]) -> bool:
    """Wait for a cleanup task to finish even if the caller is cancelled meanwhile.

    Returns:
        bool: Whether the caller was cancelled while waiting.
    """
    was_cancelled: bool = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            was_cancelled = True
    task.result()
    return was_cancelled


class TdlibSessionClient:
    """Pinned TDLib v1.8.0 session client owning one client id and one exclusive or borrowed lease.

    DATA FLOW: Requests go out through ``transport.send`` tagged with ``@extra``; responses and
        updates come back through ``TdlibGlobalReceiver`` onto this client's event loop in FIFO order.
    LIFETIME: ``acquire_session_lease`` → ``open_and_verify_version`` → auth/reads/sends → ``close``
        (or ``log_out``). The lease is released only after verified ``authorizationStateClosed``.
    """

    def __init__(
        self,
        *,
        transport: TdlibTransportProtocol,
        receiver: TdlibGlobalReceiver,
        lock_manager: ConnectorLockManager,
        connection_id: str,
        session_dir: Path,
        session_key: str,
        credential_version: int,
        config: TelegramTdlibConfigDAO,
        borrowed_lease: Optional[SessionLeaseTokenDAO] = None,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        close_timeout_seconds: float = DEFAULT_CLOSE_TIMEOUT_SECONDS,
    ) -> None:
        """Prepare an unopened client; no lease, native client or I/O exists yet."""
        self._transport: TdlibTransportProtocol = transport
        self._receiver: TdlibGlobalReceiver = receiver
        self._lock_manager: ConnectorLockManager = lock_manager
        self._connection_id: str = connection_id
        self._session_dir: Path = session_dir
        self._session_key: str = TdlibSessionKeyCodec.validate_session_key_hex(session_key=session_key)
        self._credential_version: int = credential_version
        self._config: TelegramTdlibConfigDAO = config
        self._borrowed_lease: Optional[SessionLeaseTokenDAO] = borrowed_lease
        self._request_timeout_seconds: float = request_timeout_seconds
        self._close_timeout_seconds: float = close_timeout_seconds
        self._held_session_lease: Optional[_HeldSessionLease] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._client_id: Optional[int] = None
        self._pending_requests: dict[str, asyncio.Future[dict[str, object]]] = {}
        self._current_auth_state: Optional[TdlibAuthStateDAO] = None
        self._auth_state_changed: asyncio.Event = asyncio.Event()
        self._closed_state_received: asyncio.Event = asyncio.Event()
        self._is_ready: bool = False
        self._receiver_failure: Optional[BaseException] = None
        self._is_close_requested: bool = False
        self._is_close_confirmed: bool = False
        self._is_retained: bool = False
        self._in_flight_send_requests: int = 0
        self._pending_sends: dict[TemporaryMessageKey, asyncio.Future[dict[str, object]]] = {}
        self._early_send_outcomes: OrderedDict[TemporaryMessageKey, dict[str, object]] = OrderedDict()
        self._abandoned_temp_ids: OrderedDict[TemporaryMessageKey, None] = OrderedDict()
        self._update_handlers: dict[str, Callable[[dict[str, object]], None]] = {
            "updateAuthorizationState": self._update_authorization_state,
            **{update_type: self._route_send_terminal_update for update_type in _SEND_TERMINAL_UPDATE_TYPES},
        }

    @property
    def connection_id(self) -> str:
        """Return the connection whose session directory this client owns."""
        return self._connection_id

    @property
    def session_key(self) -> str:
        """Return the plaintext hex key encrypting this client's TDLib database (never log it)."""
        return self._session_key

    @property
    def lease_token(self) -> Optional[SessionLeaseTokenDAO]:
        """Return the session lease this client owns, or ``None`` when it borrows or holds none."""
        if self._held_session_lease is None:
            return None
        return self._held_session_lease.lease_token

    def is_ready_for(self, *, credential_version: int) -> bool:
        """Return whether this open client is Ready for the given committed credential generation."""
        return (
            self._is_ready
            and self._credential_version == credential_version
            and not self._is_close_requested
            and self._receiver_failure is None
        )

    def pending_request_count(self) -> int:
        """Return how many correlated requests still await a response."""
        return len(self._pending_requests)

    async def acquire_session_lease(self) -> None:
        """Acquire ``<connection_id>.session.lock`` unless a same-owner lease was borrowed.

        Raises:
            ConnectorBusyError: Another owner holds the session lease.
        """
        if self._borrowed_lease is not None or self._held_session_lease is not None:
            return
        held_session_lease: _HeldSessionLease = _HeldSessionLease(
            lock_manager=self._lock_manager, connection_id=self._connection_id
        )
        await held_session_lease.acquire()
        self._held_session_lease = held_session_lease

    async def open_and_verify_version(self) -> None:
        """Create the native client and require TDLib v1.8.0 before any database initialization.

        WHEN: After the session lease is held and before ``setTdlibParameters``. ``getCurrentState``
            answers immediately in ``WaitTdlibParameters``; pre-init ``getOption`` would be queued.

        Raises:
            ConnectorConfigError: ``unsupported_tdlib_version`` when the runtime is not v1.8.0.
            ConnectorTransportError: TDLib did not answer in time.
        """
        self._loop = asyncio.get_running_loop()
        self._client_id = self._transport.create_client_id()
        self._receiver.register(
            client_id=self._client_id,
            loop=self._loop,
            on_message=self._receive_tdlib_event,
            on_receiver_error=self._record_receiver_failure,
        )
        current_state: dict[str, object] = await self.send_request(payload={"@type": "getCurrentState"})
        updates: object = current_state.get("updates")
        if current_state.get("@type") != "updates" or not isinstance(updates, list):
            raise ConnectorConfigError("unsupported_tdlib_version")
        if not self._is_pinned_version_reported(updates=updates):
            raise ConnectorConfigError("unsupported_tdlib_version")
        for update in updates:
            if isinstance(update, dict) and update.get("@type") == "updateAuthorizationState":
                self._update_authorization_state(update)

    async def authenticate_interactive(
        self, *, callbacks: AuthCallbacksProtocol, expect_encrypted_existing: bool
    ) -> dict[str, object]:
        """Drive every v1.8.0 authorization state to Ready using the operator's prompts.

        Args:
            callbacks (AuthCallbacksProtocol): CLI or TUI prompt owner.
            expect_encrypted_existing (bool): Whether the session directory holds a copied encrypted session.

        Returns:
            dict[str, object]: The TDLib ``user`` returned by ``getMe``.

        Raises:
            ConnectorAuthError: Rejected credentials or unsupported states.
            TdlibCopiedSessionLoggedOutError: A copied session was revoked and needs a fresh key.
            ConnectorSecurityError: The copied database is unencrypted or rejects the key.
            ConnectorTransportError: TDLib stalled or failed.
        """
        await self._drive_authorization_states(
            callbacks=callbacks, expect_encrypted_existing=expect_encrypted_existing
        )
        return await self.send_request(payload={"@type": "getMe"})

    async def ensure_ready_non_interactive(self) -> None:
        """Open an existing live session to Ready without prompting anyone.

        Raises:
            ConnectorReauthRequiredError: The session needs a phone, code, password or other prompt.
            ConnectorSecurityError: The database rejects the stored key or is unencrypted.
        """
        await self._drive_authorization_states(callbacks=None, expect_encrypted_existing=True)

    async def send_request(
        self, *, payload: Mapping[str, object], timeout_seconds: Optional[float] = None
    ) -> dict[str, object]:
        """Send one request and await the response correlated by a fresh ``@extra``.

        The pending future is always removed, including on timeout and cancellation.

        Args:
            payload (Mapping[str, object]): TDLib request object without ``@extra``.
            timeout_seconds (Optional[float]): Response bound. Defaults to the client request timeout.

        Returns:
            dict[str, object]: The correlated TDLib response.

        Raises:
            TdlibRequestError: TDLib answered with ``error``.
            ConnectorTransportError: ``tdlib_client_closed``, ``tdlib_request_timeout`` or receiver failure.
            ConnectorReauthRequiredError: Authorization was lost while waiting.
        """
        self._ensure_client_open()
        extra_id: str = str(uuid4())
        response_future: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()
        self._pending_requests[extra_id] = response_future
        try:
            self._transport.send(
                client_id=self._client_id or 0, request_json=json.dumps({**payload, "@extra": extra_id})
            )
            async with asyncio.timeout(timeout_seconds or self._request_timeout_seconds):
                return await response_future
        except TimeoutError:
            raise ConnectorTransportError("tdlib_request_timeout") from None
        finally:
            self._pending_requests.pop(extra_id, None)

    async def list_chats(self, *, list_chats_args: TelegramListChatsArgsDAO) -> TelegramReadResultDAO:
        """Load a chat list with bounded ``loadChats`` pages, treating 404 as "all chats loaded".

        Args:
            list_chats_args (TelegramListChatsArgsDAO): Chat list and limit.

        Returns:
            TelegramReadResultDAO: ``TelegramListChatsResultDAO`` data, with a warning when partial.

        Raises:
            ConnectorReauthRequiredError: The session is not Ready.
            ConnectorTransportError: TDLib failed or timed out.
        """
        self._ensure_ready()
        chat_list: dict[str, object] = {"@type": _CHAT_LIST_TYPES[list_chats_args.chat_list]}
        chat_ids: list[int] = []
        is_exhausted: bool = False
        for _load_iteration in range(MAX_LOAD_CHATS_ITERATIONS):
            is_exhausted = await self._load_more_chats(chat_list=chat_list, limit=list_chats_args.limit)
            chat_ids = await self._get_chat_ids(
                payload={"@type": "getChats", "chat_list": chat_list, "limit": list_chats_args.limit}
            )
            if is_exhausted or len(chat_ids) >= list_chats_args.limit:
                break
        is_partial: bool = not is_exhausted and len(chat_ids) < list_chats_args.limit
        chats, warnings = await self._get_chat_summaries(chat_ids=chat_ids[: list_chats_args.limit])
        return TelegramReadResultDAO(
            summary=f"Listed {len(chats)} Telegram chats from the {list_chats_args.chat_list} list.",
            data=TelegramListChatsResultDAO(
                chat_list=list_chats_args.chat_list, chats=chats, partial=is_partial, exhausted=is_exhausted
            ).model_dump(mode="json"),
            warnings=warnings + ((PARTIAL_CHAT_LIST_WARNING,) if is_partial else ()),
        )

    async def search_chats(self, *, search_chats_args: TelegramSearchChatsArgsDAO) -> TelegramReadResultDAO:
        """Search known chats, then the server when local matches are fewer than the limit.

        Args:
            search_chats_args (TelegramSearchChatsArgsDAO): Query and limit.

        Returns:
            TelegramReadResultDAO: ``TelegramSearchChatsResultDAO`` data, local matches first.

        Raises:
            ConnectorReauthRequiredError: The session is not Ready.
            ConnectorTransportError: TDLib failed or timed out.
        """
        self._ensure_ready()
        chat_ids: list[int] = await self._get_chat_ids(
            payload={
                "@type": "searchChats",
                "query": search_chats_args.query,
                "limit": search_chats_args.limit,
            }
        )
        if len(chat_ids) < search_chats_args.limit:
            server_chat_ids: list[int] = await self._get_chat_ids(
                payload={
                    "@type": "searchChatsOnServer",
                    "query": search_chats_args.query,
                    "limit": search_chats_args.limit,
                }
            )
            chat_ids = list(dict.fromkeys(chat_ids + server_chat_ids))
        chats, warnings = await self._get_chat_summaries(chat_ids=chat_ids[: search_chats_args.limit])
        return TelegramReadResultDAO(
            summary=f"Found {len(chats)} Telegram chats.",
            data=TelegramSearchChatsResultDAO(query=search_chats_args.query, chats=chats).model_dump(
                mode="json"
            ),
            warnings=warnings,
        )

    async def get_chat_messages(
        self, *, get_chat_messages_args: TelegramGetChatMessagesArgsDAO
    ) -> TelegramReadResultDAO:
        """Read one page of chat history strictly older than ``from_message_id``.

        Args:
            get_chat_messages_args (TelegramGetChatMessagesArgsDAO): Chat, limit and exclusive cursor.

        Returns:
            TelegramReadResultDAO: ``TelegramGetMessagesResultDAO`` data with the next cursor.

        Raises:
            ConnectorReauthRequiredError: The session is not Ready.
            ConnectorTransportError: TDLib failed or timed out.
        """
        self._ensure_ready()
        messages: tuple[TelegramMessageItemDAO, ...] = await self._list_messages_older_than(
            page_request={
                "@type": "getChatHistory",
                "chat_id": get_chat_messages_args.chat_id,
                "offset": 0,
                "only_local": False,
            },
            from_message_id=get_chat_messages_args.from_message_id,
            limit=get_chat_messages_args.limit,
        )
        return TelegramReadResultDAO(
            summary=f"Read {len(messages)} Telegram messages.",
            data=TelegramGetMessagesResultDAO(
                chat_id=get_chat_messages_args.chat_id,
                messages=messages,
                next_from_message_id=messages[-1].message_id if messages else None,
            ).model_dump(mode="json"),
        )

    async def search_messages(
        self, *, search_messages_args: TelegramSearchMessagesArgsDAO
    ) -> TelegramReadResultDAO:
        """Search one chat with an exclusive message cursor, or all chats with the 3-offset cursor.

        Args:
            search_messages_args (TelegramSearchMessagesArgsDAO): Query, mode and cursor of one page.

        Returns:
            TelegramReadResultDAO: ``TelegramSearchMessagesResultDAO`` data with the mode's cursor.

        Raises:
            ConnectorReauthRequiredError: The session is not Ready.
            ConnectorTransportError: TDLib failed or timed out.
        """
        self._ensure_ready()
        search_result: TelegramSearchMessagesResultDAO = (
            await self._search_chat_messages(search_messages_args=search_messages_args)
            if search_messages_args.chat_id is not None
            else await self._search_all_messages(search_messages_args=search_messages_args)
        )
        return TelegramReadResultDAO(
            summary=f"Found {len(search_result.messages)} Telegram messages.",
            data=search_result.model_dump(mode="json"),
        )

    async def send_message_and_await_terminal(
        self,
        *,
        wire_payload: Mapping[str, object],
        reconciliation_ids: dict[str, str],
        timeout_seconds: Optional[float] = None,
    ) -> TelegramSentMessageDAO:
        """Transmit a prepared ``sendMessage`` once and wait for its terminal server outcome.

        DATA FLOW: Publishes ``chat_id`` and, once known, ``temporary_message_id`` into the caller's
            ``reconciliation_ids`` accumulator before any outcome is known. Never retries.

        Args:
            wire_payload (Mapping[str, object]): Prepared v1.8.0 ``sendMessage`` request, sent verbatim.
            reconciliation_ids (dict[str, str]): Caller-owned accumulator of provider ids.
            timeout_seconds (Optional[float]): Response and terminal-update bound. Defaults to the
                client request timeout.

        Returns:
            TelegramSentMessageDAO: The server-accepted message with its final server id.

        Raises:
            ConnectorReauthRequiredError: The session is not Ready before transmission.
            ConnectorTransportError: TDLib definitely rejected the message.
            TdlibUncertainSendError: The message was transmitted but its outcome is unknown.
            asyncio.CancelledError: Cancelled; ``reconciliation_ids`` keeps the known ids.
        """
        self._ensure_ready()
        reconciliation_ids["chat_id"] = str(wire_payload["chat_id"])
        temporary_message: dict[str, object] = await self._transmit_send_message(
            wire_payload=wire_payload, reconciliation_ids=reconciliation_ids, timeout_seconds=timeout_seconds
        )
        sending_state: object = temporary_message.get("sending_state")
        if sending_state is None:
            return TelegramSentMessageDAO.from_tdlib_message(message=temporary_message)
        if isinstance(sending_state, dict) and sending_state.get("@type") == "messageSendingStateFailed":
            raise ConnectorTransportError(f"tdlib_send_failed_{sending_state.get('error_code', 0)}")
        if not isinstance(sending_state, dict) or sending_state.get("@type") != "messageSendingStatePending":
            raise TdlibUncertainSendError(
                "unknown_tdlib_sending_state", reconciliation_ids=reconciliation_ids
            )
        temporary_message_key: TemporaryMessageKey = (
            int(str(temporary_message["chat_id"])),
            int(str(temporary_message["id"])),
        )
        reconciliation_ids["temporary_message_id"] = str(temporary_message["id"])
        terminal_update: dict[str, object] = await self._wait_for_send_terminal_update(
            temporary_message_key=temporary_message_key,
            reconciliation_ids=reconciliation_ids,
            timeout_seconds=timeout_seconds,
        )
        return self._build_sent_message_from_terminal_update(
            terminal_update=terminal_update, reconciliation_ids=reconciliation_ids
        )

    async def log_out(self) -> None:
        """Log the Telegram session out remotely and wait for ``authorizationStateClosed``.

        Raises:
            ConnectorTransportError: ``tdlib_remote_logout_failed`` after a fallback local close.
            ConnectorBusyError: ``native_close_timeout`` when the fallback close is unconfirmed.
        """
        try:
            await self.send_request(payload={"@type": "logOut"})
        except ConnectorError:
            await self.close()
            raise ConnectorTransportError("tdlib_remote_logout_failed") from None
        self._is_close_requested = True
        await self.close()

    async def close(self) -> None:
        """Send ``close`` and confirm ``authorizationStateClosed`` before releasing the lease.

        WHEN: Repeated cancellation is absorbed until Closed is confirmed or the close bound elapses;
            the cancellation is then re-raised.

        Raises:
            ConnectorBusyError: ``native_close_timeout`` (``native_close_confirmed=False``); the client
                and its lease are retained until a late Closed.
            asyncio.CancelledError: Re-raised after the close outcome is recorded.
        """
        if self._is_close_confirmed or self._is_retained:
            if self._is_retained:
                raise ConnectorBusyError("native_close_timeout", native_close_confirmed=False)
            return
        if (
            self._client_id is not None
            and not self._is_close_requested
            and not self._closed_state_received.is_set()
        ):
            self._is_close_requested = True
            self._transport.send(client_id=self._client_id, request_json=json.dumps({"@type": "close"}))
        was_cancelled: bool = await self._wait_for_closed_state()
        if self._client_id is not None and not self._closed_state_received.is_set():
            self._retain_until_late_close()
            if was_cancelled:
                raise asyncio.CancelledError
            raise ConnectorBusyError("native_close_timeout", native_close_confirmed=False)
        cleanup_task: asyncio.Task[None] = asyncio.create_task(self._finish_confirmed_close())
        was_cancelled = await _await_task_despite_cancellation(task=cleanup_task) or was_cancelled
        if was_cancelled:
            raise asyncio.CancelledError

    def _ensure_client_open(self) -> None:
        """Reject requests on an unopened, closing or receiver-failed client."""
        if self._client_id is None or self._is_close_requested or self._closed_state_received.is_set():
            raise ConnectorTransportError("tdlib_client_closed")
        if self._receiver_failure is not None:
            raise ConnectorTransportError("tdlib_receiver_failed")

    def _ensure_ready(self) -> None:
        """Reject reads and sends unless the session is Ready."""
        self._ensure_client_open()
        if not self._is_ready:
            raise ConnectorReauthRequiredError("tdlib_session_requires_reauth")

    @staticmethod
    def _is_pinned_version_reported(*, updates: list[object]) -> bool:
        """Return whether ``getCurrentState`` reports ``updateOption("version", "1.8.0")``."""
        for update in updates:
            if not isinstance(update, dict) or update.get("@type") != "updateOption":
                continue
            if update.get("name") != "version":
                continue
            option_value: object = update.get("value")
            return (
                isinstance(option_value, dict)
                and option_value.get("@type") == "optionValueString"
                and option_value.get("value") == PINNED_TDLIB_VERSION
            )
        return False

    def _receive_tdlib_event(self, tdlib_event: dict[str, object]) -> None:
        """Resolve a correlated response or route an update, on this client's loop in FIFO order."""
        extra_id: object = tdlib_event.get("@extra")
        if isinstance(extra_id, str) and extra_id in self._pending_requests:
            self._complete_pending_request(extra_id=extra_id, tdlib_event=tdlib_event)
            return
        update_handler: Optional[Callable[[dict[str, object]], None]] = self._update_handlers.get(
            str(tdlib_event.get("@type"))
        )
        if update_handler is not None:
            update_handler(tdlib_event)

    def _complete_pending_request(self, *, extra_id: str, tdlib_event: dict[str, object]) -> None:
        """Complete one pending request with its response or TDLib error."""
        response_future: asyncio.Future[dict[str, object]] = self._pending_requests[extra_id]
        if response_future.done():
            return
        if tdlib_event.get("@type") != "error":
            response_future.set_result(tdlib_event)
            return
        response_future.set_exception(
            TdlibRequestError(
                tdlib_error_code=int(str(tdlib_event.get("code", 0))),
                tdlib_error_message=str(tdlib_event.get("message", "")),
            )
        )

    def _update_authorization_state(self, update: dict[str, object]) -> None:
        """Record a new authorization state; losing Ready fails reads and abandons in-flight sends."""
        authorization_state: object = update.get("authorization_state")
        auth_state: TdlibAuthStateDAO = TdlibAuthStateDAO.from_tdlib_state(
            authorization_state=authorization_state if isinstance(authorization_state, dict) else {}
        )
        was_ready: bool = self._is_ready
        self._current_auth_state = auth_state
        self._is_ready = auth_state.state_type == _READY
        self._auth_state_changed.set()
        if was_ready and not self._is_ready:
            self._fail_pending_operations(
                error_factory=lambda: ConnectorReauthRequiredError("tdlib_authorization_lost")
            )
        if auth_state.state_type != _CLOSED:
            return
        self._closed_state_received.set()
        if self._is_retained and self._loop is not None:
            RETAINED_CLOSE_REGISTRY.track_late_close(
                late_close_task=self._loop.create_task(self._finish_confirmed_close())
            )

    def _record_receiver_failure(self, error: BaseException) -> None:
        """Fail every waiter after ``td_receive`` failed; no further events will arrive."""
        self._receiver_failure = error
        self._auth_state_changed.set()
        self._fail_pending_operations(error_factory=lambda: ConnectorTransportError("tdlib_receiver_failed"))

    def _fail_pending_operations(self, *, error_factory: Callable[[], ConnectorError]) -> None:
        """Fail pending requests and pending sends with fresh errors from the factory."""
        for pending_future in (*self._pending_requests.values(), *self._pending_sends.values()):
            if not pending_future.done():
                pending_future.set_exception(error_factory())

    async def _drive_authorization_states(
        self, *, callbacks: Optional[AuthCallbacksProtocol], expect_encrypted_existing: bool
    ) -> None:
        """Answer each authorization state until Ready, within a 12-transition ceiling."""
        if self._current_auth_state is None:
            self._update_authorization_state(
                {"authorization_state": await self.send_request(payload={"@type": "getAuthorizationState"})}
            )
        for _transition_number in range(MAX_AUTH_STATE_TRANSITIONS):
            auth_state: Optional[TdlibAuthStateDAO] = self._current_auth_state
            if auth_state is None:
                raise ConnectorAuthError("unsupported_auth_state")
            if auth_state.state_type == _READY:
                return
            await self._answer_authorization_state(
                auth_state=auth_state,
                callbacks=callbacks,
                expect_encrypted_existing=expect_encrypted_existing,
            )
            await self._wait_for_authorization_state_change(previous_state_type=auth_state.state_type)
        if self._current_auth_state is not None and self._current_auth_state.state_type == _READY:
            return
        raise ConnectorAuthError("auth_loop_exceeded")

    async def _answer_authorization_state(
        self,
        *,
        auth_state: TdlibAuthStateDAO,
        callbacks: Optional[AuthCallbacksProtocol],
        expect_encrypted_existing: bool,
    ) -> None:
        """Send the one request that answers the current state, or reject an unsupported state."""
        state_answers: dict[str, Callable[[], Awaitable[None]]] = {
            "authorizationStateWaitTdlibParameters": self._send_tdlib_parameters,
            "authorizationStateWaitEncryptionKey": lambda: self._send_database_encryption_key(
                auth_state=auth_state, expect_encrypted_existing=expect_encrypted_existing
            ),
        }
        if callbacks is not None:
            state_answers.update(
                {
                    _WAIT_PHONE_NUMBER: lambda: self._send_phone_number(
                        callbacks=callbacks, expect_encrypted_existing=expect_encrypted_existing
                    ),
                    "authorizationStateWaitCode": lambda: self._send_authentication_code(callbacks=callbacks),
                    "authorizationStateWaitPassword": lambda: self._send_authentication_password(
                        auth_state=auth_state, callbacks=callbacks
                    ),
                }
            )
        state_answer: Optional[Callable[[], Awaitable[None]]] = state_answers.get(auth_state.state_type)
        if state_answer is not None:
            await state_answer()
            return
        if callbacks is None:
            raise ConnectorReauthRequiredError("tdlib_session_requires_reauth")
        raise ConnectorAuthError(
            _UNSUPPORTED_AUTH_STATE_ERROR_CODES.get(auth_state.state_type, "unsupported_auth_state")
        )

    async def _wait_for_authorization_state_change(self, *, previous_state_type: str) -> None:
        """Wait for a state different from the one just answered, coalescing duplicates."""
        try:
            async with asyncio.timeout(self._request_timeout_seconds):
                while (
                    self._current_auth_state is None
                    or self._current_auth_state.state_type == previous_state_type
                ):
                    if self._receiver_failure is not None:
                        raise ConnectorTransportError("tdlib_receiver_failed")
                    self._auth_state_changed.clear()
                    await self._auth_state_changed.wait()
        except TimeoutError:
            raise ConnectorTransportError("tdlib_auth_state_timeout") from None

    async def _send_tdlib_parameters(self) -> None:
        """Send nested v1.8.0 ``tdlibParameters``; message DB implies chat-info and file databases."""
        await self.send_request(
            payload={
                "@type": "setTdlibParameters",
                "parameters": {
                    "@type": "tdlibParameters",
                    "use_test_dc": False,
                    "database_directory": str(self._session_dir / "db"),
                    "files_directory": str(self._session_dir / "files"),
                    "use_file_database": True,
                    "use_chat_info_database": True,
                    "use_message_database": True,
                    "use_secret_chats": False,
                    "api_id": self._config.api_id,
                    "api_hash": self._config.api_hash,
                    "system_language_code": "en",
                    "device_model": "Slo CLI",
                    "system_version": "",
                    "application_version": _APPLICATION_VERSION,
                    "enable_storage_optimizer": True,
                    "ignore_file_names": True,
                },
            }
        )

    async def _send_database_encryption_key(
        self, *, auth_state: TdlibAuthStateDAO, expect_encrypted_existing: bool
    ) -> None:
        """Open the TDLib database with the base64 form of the session key.

        Raises:
            ConnectorSecurityError: An existing database is unencrypted or rejects the key.
        """
        if expect_encrypted_existing and auth_state.is_encrypted is False:
            raise ConnectorSecurityError("unencrypted_tdlib_database")
        try:
            await self.send_request(
                payload={
                    "@type": "checkDatabaseEncryptionKey",
                    "encryption_key": TdlibSessionKeyCodec.encode_tdlib_db_key_base64(
                        session_key=self._session_key
                    ),
                }
            )
        except TdlibRequestError:
            raise ConnectorSecurityError("invalid_tdlib_session_key") from None

    async def _send_phone_number(
        self, *, callbacks: AuthCallbacksProtocol, expect_encrypted_existing: bool
    ) -> None:
        """Prompt for and send the phone number; a copied session asking for one was revoked.

        Raises:
            TdlibCopiedSessionLoggedOutError: The copied session must be replaced with a fresh key.
            ConnectorAuthError: ``invalid_phone_number`` or a TDLib rejection.
        """
        if expect_encrypted_existing:
            raise TdlibCopiedSessionLoggedOutError("tdlib_copied_session_logged_out")
        raw_phone_number: str = await callbacks.prompt_text(
            prompt_label="Telegram phone number (international format, e.g. +15551234567)",
            field_name="phone_number",
        )
        self._register_secret(secret=raw_phone_number)
        phone_number: str = raw_phone_number.strip().replace(" ", "").replace("-", "")
        self._register_secret(secret=phone_number)
        if not _is_phone_number(phone_number=phone_number):
            raise ConnectorAuthError("invalid_phone_number")
        await self._send_authentication_request(
            payload={"@type": "setAuthenticationPhoneNumber", "phone_number": phone_number, "settings": None}
        )

    async def _send_authentication_code(self, *, callbacks: AuthCallbacksProtocol) -> None:
        """Prompt for and send the verification code."""
        code: str = (
            await callbacks.prompt_secret(prompt_label="Telegram verification code", field_name="auth_code")
        ).strip()
        self._register_secret(secret=code)
        if not code:
            raise ConnectorAuthError("empty_auth_code")
        await self._send_authentication_request(payload={"@type": "checkAuthenticationCode", "code": code})

    async def _send_authentication_password(
        self, *, auth_state: TdlibAuthStateDAO, callbacks: AuthCallbacksProtocol
    ) -> None:
        """Prompt with the sanitized hint and send the 2FA password."""
        hint_suffix: str = f" (hint: {auth_state.password_hint})" if auth_state.password_hint else ""
        password: str = await callbacks.prompt_secret(
            prompt_label=f"Telegram two-factor password{hint_suffix}", field_name="two_factor_password"
        )
        self._register_secret(secret=password)
        if not password:
            raise ConnectorAuthError("empty_two_factor_password")
        await self._send_authentication_request(
            payload={"@type": "checkAuthenticationPassword", "password": password}
        )

    async def _send_authentication_request(self, *, payload: Mapping[str, object]) -> None:
        """Send one credential request, mapping TDLib rejections to safe auth error codes."""
        try:
            await self.send_request(payload=payload)
        except TdlibRequestError as error:
            raise ConnectorAuthError(
                _AUTH_ERROR_CODES_BY_TDLIB_MESSAGE.get(
                    error.tdlib_error_message.split(" ")[0], "tdlib_auth_rejected"
                )
            ) from None

    @staticmethod
    def _register_secret(*, secret: str) -> None:
        """Register an operator-entered secret with the active operation redactor."""
        active_redactor: Optional[SecretRedactor] = SecretRedactor.active()
        if active_redactor is not None:
            active_redactor.register_secret(value=secret)

    async def _load_more_chats(self, *, chat_list: Mapping[str, object], limit: int) -> bool:
        """Ask TDLib to load more chats; return whether TDLib reported that every chat is loaded."""
        try:
            await self.send_request(payload={"@type": "loadChats", "chat_list": chat_list, "limit": limit})
        except TdlibRequestError as error:
            if error.tdlib_error_code != 404:
                raise
            return True
        return False

    async def _get_chat_ids(self, *, payload: Mapping[str, object]) -> list[int]:
        """Return the ``chat_ids`` of a ``chats`` response."""
        chats: dict[str, object] = await self.send_request(payload=payload)
        chat_ids: object = chats.get("chat_ids")
        return (
            [int(chat_id) for chat_id in chat_ids if isinstance(chat_id, int)]
            if isinstance(chat_ids, list)
            else []
        )

    async def _get_chat_summaries(
        self, *, chat_ids: list[int]
    ) -> tuple[tuple[TelegramChatSummaryDAO, ...], tuple[str, ...]]:
        """Fetch chats sequentially, skipping inaccessible chats with a safe warning."""
        chats: list[TelegramChatSummaryDAO] = []
        warnings: list[str] = []
        for chat_id in chat_ids:
            try:
                chat: dict[str, object] = await self.send_request(
                    payload={"@type": "getChat", "chat_id": chat_id}
                )
            except TdlibRequestError:
                warnings.append(f"Telegram chat {chat_id} is not accessible.")
                continue
            chats.append(TelegramChatSummaryDAO.from_tdlib_chat(chat=chat))
        return tuple(chats), tuple(warnings)

    async def _list_messages_older_than(
        self, *, page_request: Mapping[str, object], from_message_id: int, limit: int
    ) -> tuple[TelegramMessageItemDAO, ...]:
        """Return up to ``limit`` messages strictly older than ``from_message_id``.

        TDLib's ``from_message_id`` is inclusive with ``offset=0``; one extra message is requested and
        the anchor filtered out. A batch holding only the anchor triggers one follow-up from the
        next older id, so ``limit=1`` paging never stalls on the anchor.
        """
        if from_message_id == 0:
            newest_messages: list[dict[str, object]] = await self._find_messages(
                payload={**page_request, "from_message_id": 0, "limit": limit}
            )
            return tuple(
                TelegramMessageItemDAO.from_tdlib_message(message=message)
                for message in newest_messages[:limit]
            )
        anchored_messages: list[dict[str, object]] = await self._find_messages(
            payload={
                **page_request,
                "from_message_id": from_message_id,
                "limit": min(limit + 1, MAX_TDLIB_PAGE_LIMIT),
            }
        )
        older_messages: list[dict[str, object]] = [
            message for message in anchored_messages if int(str(message["id"])) < from_message_id
        ]
        if not older_messages and len(anchored_messages) == 1 and from_message_id > 1:
            older_messages = [
                message
                for message in await self._find_messages(
                    payload={**page_request, "from_message_id": from_message_id - 1, "limit": limit}
                )
                if int(str(message["id"])) < from_message_id
            ]
        return tuple(
            TelegramMessageItemDAO.from_tdlib_message(message=message) for message in older_messages[:limit]
        )

    async def _find_messages(self, *, payload: Mapping[str, object]) -> list[dict[str, object]]:
        """Return the non-null ``messages`` of a TDLib ``messages`` response."""
        messages_response: dict[str, object] = await self.send_request(payload=payload)
        messages: object = messages_response.get("messages")
        return (
            [message for message in messages if isinstance(message, dict)]
            if isinstance(messages, list)
            else []
        )

    async def _search_chat_messages(
        self, *, search_messages_args: TelegramSearchMessagesArgsDAO
    ) -> TelegramSearchMessagesResultDAO:
        """Search one chat with the exclusive ``from_message_id`` cursor."""
        messages: tuple[TelegramMessageItemDAO, ...] = await self._list_messages_older_than(
            page_request={
                "@type": "searchChatMessages",
                "chat_id": search_messages_args.chat_id,
                "query": search_messages_args.query,
                "sender_id": None,
                "offset": 0,
                "filter": None,
                "message_thread_id": 0,
            },
            from_message_id=search_messages_args.from_message_id,
            limit=search_messages_args.limit,
        )
        return TelegramSearchMessagesResultDAO(
            query=search_messages_args.query,
            chat_id=search_messages_args.chat_id,
            messages=messages,
            next_from_message_id=messages[-1].message_id if messages else None,
        )

    async def _search_all_messages(
        self, *, search_messages_args: TelegramSearchMessagesArgsDAO
    ) -> TelegramSearchMessagesResultDAO:
        """Search all chats with the v1.8.0 ``(offset_date, offset_chat_id, offset_message_id)`` cursor."""
        raw_messages: list[dict[str, object]] = await self._find_messages(
            payload={
                "@type": "searchMessages",
                "chat_list": (
                    {"@type": _CHAT_LIST_TYPES[search_messages_args.chat_list]}
                    if search_messages_args.chat_list
                    else None
                ),
                "query": search_messages_args.query,
                "offset_date": search_messages_args.offset_date,
                "offset_chat_id": search_messages_args.offset_chat_id,
                "offset_message_id": search_messages_args.offset_message_id,
                "limit": search_messages_args.limit,
                "filter": None,
                "min_date": 0,
                "max_date": 0,
            }
        )
        messages: tuple[TelegramMessageItemDAO, ...] = tuple(
            TelegramMessageItemDAO.from_tdlib_message(message=message) for message in raw_messages
        )
        last_message: Optional[dict[str, object]] = raw_messages[-1] if raw_messages else None
        return TelegramSearchMessagesResultDAO(
            query=search_messages_args.query,
            messages=messages,
            next_offset_date=int(str(last_message["date"])) if last_message else None,
            next_offset_chat_id=int(str(last_message["chat_id"])) if last_message else None,
            next_offset_message_id=int(str(last_message["id"])) if last_message else None,
        )

    async def _transmit_send_message(
        self,
        *,
        wire_payload: Mapping[str, object],
        reconciliation_ids: dict[str, str],
        timeout_seconds: Optional[float],
    ) -> dict[str, object]:
        """Transmit ``sendMessage`` and return its validated ``message`` response.

        While this request is in flight, terminal updates that overtake the response are buffered.

        Raises:
            ConnectorTransportError: TDLib answered ``error`` (definite rejection).
            TdlibUncertainSendError: Timeout, auth loss, receiver failure, close or malformed response.
        """
        self._in_flight_send_requests += 1
        try:
            sent_message: dict[str, object] = await self.send_request(
                payload=wire_payload, timeout_seconds=timeout_seconds
            )
        except TdlibRequestError as error:
            raise ConnectorTransportError(f"tdlib_send_failed_{error.tdlib_error_code}") from None
        except ConnectorError as error:
            raise TdlibUncertainSendError(
                self._build_uncertain_send_error_code(error=error), reconciliation_ids=reconciliation_ids
            ) from None
        finally:
            self._in_flight_send_requests -= 1
        if not self._is_valid_message_response(message=sent_message):
            raise TdlibUncertainSendError("malformed_send_response", reconciliation_ids=reconciliation_ids)
        return sent_message

    @staticmethod
    def _is_valid_message_response(*, message: Mapping[str, object]) -> bool:
        """Return whether a send response is a ``message`` with integer id, chat id and date."""
        return message.get("@type") == "message" and all(
            isinstance(message.get(field_name), int) and not isinstance(message.get(field_name), bool)
            for field_name in ("id", "chat_id", "date")
        )

    async def _wait_for_send_terminal_update(
        self,
        *,
        temporary_message_key: TemporaryMessageKey,
        reconciliation_ids: dict[str, str],
        timeout_seconds: Optional[float],
    ) -> dict[str, object]:
        """Return the terminal update for a pending message, abandoning it on any interruption.

        Raises:
            TdlibUncertainSendError: Timeout, auth loss, receiver failure or close before a terminal update.
            asyncio.CancelledError: Cancelled; the temporary id is tombstoned against late updates.
        """
        early_send_outcome: Optional[dict[str, object]] = self._early_send_outcomes.pop(
            temporary_message_key, None
        )
        if early_send_outcome is not None:
            return early_send_outcome
        terminal_update_future: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()
        self._pending_sends[temporary_message_key] = terminal_update_future
        try:
            async with asyncio.timeout(timeout_seconds or self._request_timeout_seconds):
                return await terminal_update_future
        except TimeoutError:
            self._abandon_temporary_message(temporary_message_key=temporary_message_key)
            raise TdlibUncertainSendError(
                "tdlib_send_timeout", reconciliation_ids=reconciliation_ids
            ) from None
        except ConnectorError as error:
            self._abandon_temporary_message(temporary_message_key=temporary_message_key)
            raise TdlibUncertainSendError(
                self._build_uncertain_send_error_code(error=error), reconciliation_ids=reconciliation_ids
            ) from None
        except asyncio.CancelledError:
            self._abandon_temporary_message(temporary_message_key=temporary_message_key)
            raise
        finally:
            self._pending_sends.pop(temporary_message_key, None)

    @staticmethod
    def _build_uncertain_send_error_code(*, error: ConnectorError) -> str:
        """Name why a transmitted send lost its outcome."""
        return _UNCERTAIN_SEND_ERROR_CODES.get(error.error_code or "", "tdlib_send_outcome_unknown")

    def _abandon_temporary_message(self, *, temporary_message_key: TemporaryMessageKey) -> None:
        """Tombstone a temporary id so late terminal updates are ignored, never buffered."""
        self._abandoned_temp_ids[temporary_message_key] = None
        while len(self._abandoned_temp_ids) > MAX_ABANDONED_TEMP_IDS:
            self._abandoned_temp_ids.popitem(last=False)

    def _route_send_terminal_update(self, update: dict[str, object]) -> None:
        """Route a terminal send update to its waiter, the early buffer, or nowhere."""
        for temporary_message_key in self._find_temporary_message_keys(update=update):
            pending_send: Optional[asyncio.Future[dict[str, object]]] = self._pending_sends.pop(
                temporary_message_key, None
            )
            if pending_send is not None:
                if not pending_send.done():
                    pending_send.set_result(update)
                continue
            if temporary_message_key in self._abandoned_temp_ids or self._in_flight_send_requests == 0:
                continue
            self._early_send_outcomes[temporary_message_key] = update
            while len(self._early_send_outcomes) > MAX_EARLY_SEND_OUTCOMES:
                self._early_send_outcomes.popitem(last=False)

    @staticmethod
    def _find_temporary_message_keys(*, update: Mapping[str, object]) -> list[TemporaryMessageKey]:
        """Return the ``(chat_id, temporary_message_id)`` keys a terminal update refers to."""
        if update.get("@type") == "updateDeleteMessages":
            message_ids: object = update.get("message_ids")
            if update.get("is_permanent") is not True or not isinstance(message_ids, list):
                return []
            return [
                (int(str(update["chat_id"])), int(message_id))
                for message_id in message_ids
                if isinstance(message_id, int)
            ]
        message: object = update.get("message")
        if not isinstance(message, dict) or not isinstance(update.get("old_message_id"), int):
            return []
        return [(int(str(message["chat_id"])), int(str(update["old_message_id"])))]

    @staticmethod
    def _build_sent_message_from_terminal_update(
        *, terminal_update: Mapping[str, object], reconciliation_ids: dict[str, str]
    ) -> TelegramSentMessageDAO:
        """Map a terminal update to the final server message or a definite/uncertain failure."""
        if terminal_update.get("@type") == "updateMessageSendFailed":
            raise ConnectorTransportError(f"tdlib_send_failed_{terminal_update.get('error_code', 0)}")
        final_message: object = terminal_update.get("message")
        if terminal_update.get("@type") != "updateMessageSendSucceeded" or not isinstance(
            final_message, dict
        ):
            raise TdlibUncertainSendError(
                "tdlib_pending_message_deleted", reconciliation_ids=reconciliation_ids
            )
        return TelegramSentMessageDAO.from_tdlib_message(message=final_message)

    async def _wait_for_closed_state(self) -> bool:
        """Wait up to the close bound for ``authorizationStateClosed``, absorbing cancellation.

        Returns:
            bool: Whether the caller was cancelled while waiting.
        """
        if self._client_id is None:
            return False
        closed_state_waiter: asyncio.Task[bool] = asyncio.create_task(self._closed_state_received.wait())
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        close_deadline: float = loop.time() + self._close_timeout_seconds
        was_cancelled: bool = False
        try:
            while not closed_state_waiter.done() and self._receiver_failure is None:
                remaining_seconds: float = close_deadline - loop.time()
                if remaining_seconds <= 0:
                    break
                try:
                    await asyncio.wait({closed_state_waiter}, timeout=remaining_seconds)
                except asyncio.CancelledError:
                    was_cancelled = True
        finally:
            if not closed_state_waiter.done():
                closed_state_waiter.cancel()
        return was_cancelled

    def _retain_until_late_close(self) -> None:
        """Hand this unconfirmed client and its lease to the retained-close registry."""
        self._is_retained = True
        RETAINED_CLOSE_REGISTRY.retain(connection_id=self._connection_id, session_client=self)

    async def _finish_confirmed_close(self) -> None:
        """Unregister from the receiver and release the lease once Closed is confirmed (idempotent)."""
        if self._is_close_confirmed:
            return
        self._is_close_confirmed = True
        self._is_close_requested = True
        self._fail_pending_operations(error_factory=lambda: ConnectorTransportError("tdlib_client_closed"))
        if self._client_id is not None:
            await asyncio.to_thread(self._receiver.unregister, client_id=self._client_id)
        if self._held_session_lease is not None:
            await self._held_session_lease.release()
            self._held_session_lease = None
        RETAINED_CLOSE_REGISTRY.release(connection_id=self._connection_id, session_client=self)
        self._is_retained = False


def _is_phone_number(*, phone_number: str) -> bool:
    """Return whether a phone number is in international ``+<digits>`` format."""
    return _PHONE_NUMBER_RE.fullmatch(phone_number) is not None
