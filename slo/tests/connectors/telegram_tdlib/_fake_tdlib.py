"""A small TDLib v1.8.0 schema- and state-validating fake transport for offline connector tests.

The fake replaces only the third-party ``libtdjson`` boundary (``TdlibTransportProtocol``). It keeps
its session markers as real files inside the TDLib ``database_directory`` so that copying, promoting
and deleting session directories is exercised on the real filesystem.
"""

from __future__ import annotations

import base64
import hashlib
import json
import queue
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Optional

WAIT_PARAMETERS: str = "authorizationStateWaitTdlibParameters"
WAIT_KEY: str = "authorizationStateWaitEncryptionKey"
WAIT_PHONE: str = "authorizationStateWaitPhoneNumber"
WAIT_CODE: str = "authorizationStateWaitCode"
WAIT_PASSWORD: str = "authorizationStateWaitPassword"
READY: str = "authorizationStateReady"
LOGGING_OUT: str = "authorizationStateLoggingOut"
CLOSING: str = "authorizationStateClosing"
CLOSED: str = "authorizationStateClosed"
_TEMPORARY_MESSAGE_ID_BASE: int = 1_000_000_000
_REQUIRED_TDLIB_PARAMETERS: dict[str, object] = {
    "use_test_dc": False,
    "use_file_database": True,
    "use_chat_info_database": True,
    "use_message_database": True,
    "use_secret_chats": False,
    "enable_storage_optimizer": True,
    "ignore_file_names": True,
}
_SEND_MESSAGE_KEYS: frozenset[str] = frozenset(
    {
        "@type",
        "@extra",
        "chat_id",
        "message_thread_id",
        "reply_to_message_id",
        "options",
        "reply_markup",
        "input_message_content",
    }
)


class FakeTelegramAccount:
    """Scripted remote Telegram account state and the outcomes the fake TDLib produces for it."""

    def __init__(
        self,
        *,
        user_id: int = 424242,
        username: str = "alice",
        phone_number: str = "+15550001234",
        code: str = "24680",
        password: Optional[str] = "correct horse battery",
        chat_titles_by_list: Optional[Mapping[str, list[tuple[int, str]]]] = None,
        messages_by_chat_id: Optional[Mapping[int, list[tuple[int, str]]]] = None,
    ) -> None:
        """Describe the account; every field is synthetic and never a real Telegram identity."""
        self.user_id: int = user_id
        self.username: str = username
        self.first_name: str = "Alice"
        self.phone_number: str = phone_number
        self.code: str = code
        self.password: Optional[str] = password
        self.chat_titles_by_list: dict[str, list[tuple[int, str]]] = dict(chat_titles_by_list or {"main": []})
        self.messages_by_chat_id: dict[int, list[tuple[int, str]]] = dict(messages_by_chat_id or {})
        self.version: str = "1.8.0"
        self.state_after_phone: Optional[str] = WAIT_CODE
        self.state_after_code: Optional[str] = None
        self.duplicate_initial_state: bool = False
        self.load_chats_page_size: int = 2
        self.history_batch_size: int = 100
        self.withhold_closed: bool = False
        self.logout_fails: bool = False
        self.send_outcome: str = "pending_then_succeeded"
        self.echo_encryption_key_in_errors: bool = False
        self.remotely_revoked: bool = False


class FakeTdlibTransport:
    """Thread-safe fake libtdjson: requests arrive via ``send``; events leave via ``receive``."""

    def __init__(self, *, account: FakeTelegramAccount) -> None:
        """Create an idle fake with no clients."""
        self.account: FakeTelegramAccount = account
        self.requests: list[dict[str, object]] = []
        self.created_client_ids: list[int] = []
        self.executed_requests: list[str] = []
        self._events: "queue.Queue[str]" = queue.Queue()
        self._state_lock: threading.Lock = threading.Lock()
        self._auth_state_by_client_id: dict[int, str] = {}
        self._database_dir_by_client_id: dict[int, Path] = {}
        self._loaded_chat_count_by_list: dict[str, int] = {}
        self._withheld_closed_client_ids: list[int] = []
        self._next_temporary_message_id: int = _TEMPORARY_MESSAGE_ID_BASE
        self._fail_next_receive: bool = False
        self._last_encryption_key: str = ""
        self._answers_by_request_type: dict[str, Callable[..., None]] = {
            "getCurrentState": self._answer_current_state,
            "getAuthorizationState": self._answer_authorization_state,
            "setTdlibParameters": self._answer_tdlib_parameters,
            "checkDatabaseEncryptionKey": self._answer_database_encryption_key,
            "setAuthenticationPhoneNumber": self._answer_phone_number,
            "checkAuthenticationCode": self._answer_authentication_code,
            "checkAuthenticationPassword": self._answer_authentication_password,
            "getMe": self._answer_current_user,
            "close": self._answer_close,
            "logOut": self._answer_log_out,
            "loadChats": self._answer_load_chats,
            "getChats": self._answer_chat_ids,
            "getChat": self._answer_chat,
            "searchChats": self._answer_local_chat_search,
            "searchChatsOnServer": self._answer_server_chat_search,
            "getChatHistory": self._answer_chat_history,
            "searchChatMessages": self._answer_chat_message_search,
            "searchMessages": self._answer_global_message_search,
            "sendMessage": self._answer_send_message,
        }

    def create_client_id(self) -> int:
        """Allocate a client id; TDLib emits WaitTdlibParameters once the client starts."""
        with self._state_lock:
            client_id: int = len(self.created_client_ids) + 1
            self.created_client_ids.append(client_id)
            self._auth_state_by_client_id[client_id] = WAIT_PARAMETERS
        return client_id

    def send(self, *, client_id: int, request_json: str) -> None:
        """Validate one v1.8.0 request and queue its response and updates."""
        tdlib_request: dict[str, object] = json.loads(request_json)
        with self._state_lock:
            self.requests.append({**tdlib_request, "@client_id": client_id})
            self._answer_request(client_id=client_id, tdlib_request=tdlib_request)

    def receive(self, *, timeout_seconds: float) -> Optional[str]:
        """Return the next queued event, polling briefly so receiver shutdown stays fast."""
        if self._fail_next_receive:
            self._fail_next_receive = False
            raise RuntimeError("td_receive failed")
        try:
            return self._events.get(timeout=min(timeout_seconds, 0.02))
        except queue.Empty:
            return None

    def execute(self, *, request_json: str) -> Optional[str]:
        """Record a synchronous request; the fake accepts every log configuration."""
        self.executed_requests.append(request_json)
        return json.dumps({"@type": "ok"})

    def request_types(self, *, client_id: Optional[int] = None) -> list[str]:
        """Return recorded request types, optionally for one client."""
        return [
            str(tdlib_request["@type"])
            for tdlib_request in self.requests
            if client_id is None or tdlib_request["@client_id"] == client_id
        ]

    def push_update(self, *, client_id: int, update: dict[str, object]) -> None:
        """Queue an unsolicited update for one client."""
        self._events.put(json.dumps({**update, "@client_id": client_id}))

    def push_authorization_state(self, *, client_id: int, state_type: str) -> None:
        """Move a client to a new authorization state and announce it."""
        with self._state_lock:
            self._update_auth_state(client_id=client_id, state_type=state_type)

    def fail_next_receive(self) -> None:
        """Make the next ``td_receive`` raise, simulating a native receiver failure."""
        self._fail_next_receive = True

    def release_withheld_closed(self) -> None:
        """Deliver every ``authorizationStateClosed`` the account previously withheld."""
        with self._state_lock:
            for client_id in self._withheld_closed_client_ids:
                self._announce_auth_state(client_id=client_id, state_type=CLOSED)
            self._withheld_closed_client_ids.clear()

    def _answer_request(self, *, client_id: int, tdlib_request: dict[str, object]) -> None:
        """Dispatch one request to its v1.8.0 behavior."""
        request_type: str = str(tdlib_request.get("@type"))
        if request_type == "getOption" and self._auth_state_by_client_id[client_id] == WAIT_PARAMETERS:
            return  # Td.cpp:3058-3100 queues getOption until initialization; it never answers here.
        answer: Optional[Callable[..., None]] = self._answers_by_request_type.get(request_type)
        if answer is None:
            self._respond_error(client_id=client_id, tdlib_request=tdlib_request, code=400, message="Unknown")
            return
        answer(client_id=client_id, tdlib_request=tdlib_request)

    def _respond(
        self, *, client_id: int, tdlib_request: Mapping[str, object], response: dict[str, object]
    ) -> None:
        """Queue a response correlated by ``@extra``."""
        self._events.put(
            json.dumps({**response, "@extra": tdlib_request.get("@extra"), "@client_id": client_id})
        )

    def _respond_ok(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Queue an ``ok`` response."""
        self._respond(client_id=client_id, tdlib_request=tdlib_request, response={"@type": "ok"})

    def _respond_error(
        self, *, client_id: int, tdlib_request: Mapping[str, object], code: int, message: str
    ) -> None:
        """Queue an ``error`` response, optionally echoing a value the test wants scrubbed."""
        echoed_message: str = (
            f"{message} {self._last_encryption_key}"
            if self.account.echo_encryption_key_in_errors
            else message
        )
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response={"@type": "error", "code": code, "message": echoed_message},
        )

    def _announce_auth_state(self, *, client_id: int, state_type: str) -> None:
        """Queue an ``updateAuthorizationState`` without changing stored state."""
        self._events.put(
            json.dumps(
                {
                    "@type": "updateAuthorizationState",
                    "authorization_state": self._build_auth_state(client_id=client_id, state_type=state_type),
                    "@client_id": client_id,
                }
            )
        )

    def _update_auth_state(self, *, client_id: int, state_type: str) -> None:
        """Store and announce a new authorization state, withholding Closed when scripted."""
        self._auth_state_by_client_id[client_id] = state_type
        if state_type == CLOSED and self.account.withhold_closed:
            self._withheld_closed_client_ids.append(client_id)
            return
        self._announce_auth_state(client_id=client_id, state_type=state_type)

    def _build_auth_state(self, *, client_id: int, state_type: str) -> dict[str, object]:
        """Build an AuthorizationState object for the client."""
        auth_state: dict[str, object] = {"@type": state_type}
        if state_type == WAIT_KEY:
            auth_state["is_encrypted"] = self._key_file(client_id=client_id).exists()
        if state_type == WAIT_PASSWORD:
            auth_state["password_hint"] = "pet name\nwith\x07controls" + "x" * 80
        return auth_state

    def _key_file(self, *, client_id: int) -> Path:
        """Return the real marker file holding the database key digest."""
        return self._database_dir_by_client_id[client_id] / "fake_td.key"

    def _authorized_file(self, *, client_id: int) -> Path:
        """Return the real marker file recording an authorized local session."""
        return self._database_dir_by_client_id[client_id] / "fake_td.authorized"

    def _answer_current_state(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Answer immediately in every state with the version option and current auth state."""
        state_type: str = self._auth_state_by_client_id[client_id]
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response={
                "@type": "updates",
                "updates": [
                    {
                        "@type": "updateOption",
                        "name": "version",
                        "value": {"@type": "optionValueString", "value": self.account.version},
                    },
                    {
                        "@type": "updateAuthorizationState",
                        "authorization_state": self._build_auth_state(
                            client_id=client_id, state_type=state_type
                        ),
                    },
                ],
            },
        )
        if self.account.duplicate_initial_state:
            self._announce_auth_state(client_id=client_id, state_type=state_type)

    def _answer_authorization_state(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Return the current AuthorizationState."""
        state_type: str = self._auth_state_by_client_id[client_id]
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response=self._build_auth_state(client_id=client_id, state_type=state_type),
        )

    def _answer_tdlib_parameters(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Require the nested v1.8.0 ``tdlibParameters`` object and an existing database directory."""
        tdlib_parameters: object = tdlib_request.get("parameters")
        if (
            self._auth_state_by_client_id[client_id] != WAIT_PARAMETERS
            or not isinstance(tdlib_parameters, dict)
            or tdlib_parameters.get("@type") != "tdlibParameters"
            or any(tdlib_parameters.get(name) != value for name, value in _REQUIRED_TDLIB_PARAMETERS.items())
            or not isinstance(tdlib_parameters.get("api_id"), int)
            or not Path(str(tdlib_parameters.get("database_directory"))).is_dir()
        ):
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=400, message="Bad parameters"
            )
            return
        self._database_dir_by_client_id[client_id] = Path(str(tdlib_parameters["database_directory"]))
        self._respond_ok(client_id=client_id, tdlib_request=tdlib_request)
        self._update_auth_state(client_id=client_id, state_type=WAIT_KEY)

    def _answer_database_encryption_key(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Require a 32-byte base64 key matching any key that already encrypted this database."""
        encryption_key: str = str(tdlib_request.get("encryption_key", ""))
        self._last_encryption_key = encryption_key
        try:
            is_valid_key: bool = len(encryption_key) == 44 and len(base64.b64decode(encryption_key)) == 32
        except ValueError:
            is_valid_key = False
        key_digest: str = hashlib.sha256(encryption_key.encode("ascii")).hexdigest()
        key_file: Path = self._key_file(client_id=client_id)
        if not is_valid_key or (key_file.exists() and key_file.read_text(encoding="utf-8") != key_digest):
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=401, message="Wrong password"
            )
            return
        key_file.write_text(key_digest, encoding="utf-8")
        self._respond_ok(client_id=client_id, tdlib_request=tdlib_request)
        is_authorized: bool = (
            self._authorized_file(client_id=client_id).exists() and not self.account.remotely_revoked
        )
        self._update_auth_state(client_id=client_id, state_type=READY if is_authorized else WAIT_PHONE)

    def _answer_phone_number(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Accept only the account's phone number, then move to the scripted next state."""
        if tdlib_request.get("phone_number") != self.account.phone_number or "settings" not in tdlib_request:
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=400, message="PHONE_NUMBER_INVALID"
            )
            return
        self._respond_ok(client_id=client_id, tdlib_request=tdlib_request)
        if self.account.state_after_phone is not None:
            self._update_auth_state(client_id=client_id, state_type=self.account.state_after_phone)

    def _answer_authentication_code(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Accept only the account's code, then require 2FA or become ready."""
        if tdlib_request.get("code") != self.account.code:
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=400, message="PHONE_CODE_INVALID"
            )
            return
        self._respond_ok(client_id=client_id, tdlib_request=tdlib_request)
        next_state: str = self.account.state_after_code or (WAIT_PASSWORD if self.account.password else READY)
        self._become_state(client_id=client_id, state_type=next_state)

    def _answer_authentication_password(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Accept only the account's 2FA password, then become ready."""
        if tdlib_request.get("password") != self.account.password:
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=400, message="PASSWORD_HASH_INVALID"
            )
            return
        self._respond_ok(client_id=client_id, tdlib_request=tdlib_request)
        self._become_state(client_id=client_id, state_type=READY)

    def _become_state(self, *, client_id: int, state_type: str) -> None:
        """Enter a state, persisting the authorized marker on Ready."""
        if state_type == READY:
            self._authorized_file(client_id=client_id).write_text(str(self.account.user_id), encoding="utf-8")
        self._update_auth_state(client_id=client_id, state_type=state_type)

    def _answer_current_user(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Return the account's ``user`` object."""
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response={
                "@type": "user",
                "id": self.account.user_id,
                "first_name": self.account.first_name,
                "last_name": "",
                "username": self.account.username,
                "phone_number": self.account.phone_number.removeprefix("+"),
            },
        )

    def _answer_close(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Close the client: ok, Closing, then Closed (unless the account withholds Closed)."""
        self._respond_ok(client_id=client_id, tdlib_request=tdlib_request)
        self._update_auth_state(client_id=client_id, state_type=CLOSING)
        self._update_auth_state(client_id=client_id, state_type=CLOSED)

    def _answer_log_out(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Log out remotely, or fail like an offline network when scripted."""
        if self.account.logout_fails:
            self._respond_error(client_id=client_id, tdlib_request=tdlib_request, code=500, message="NETWORK")
            return
        self._respond_ok(client_id=client_id, tdlib_request=tdlib_request)
        self._authorized_file(client_id=client_id).unlink(missing_ok=True)
        self.account.remotely_revoked = True
        self._update_auth_state(client_id=client_id, state_type=LOGGING_OUT)
        self._update_auth_state(client_id=client_id, state_type=CLOSED)

    def _answer_load_chats(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Load one more page of a chat list, answering 404 once every chat is loaded."""
        chat_list_name: str = self._chat_list_name(chat_list=tdlib_request.get("chat_list"))
        loaded_count: int = self._loaded_chat_count_by_list.get(chat_list_name, 0)
        if loaded_count >= len(self.account.chat_titles_by_list.get(chat_list_name, [])):
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=404, message="Not Found"
            )
            return
        self._loaded_chat_count_by_list[chat_list_name] = loaded_count + self.account.load_chats_page_size
        self._respond_ok(client_id=client_id, tdlib_request=tdlib_request)

    def _answer_chat_ids(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Return the already-loaded chat ids of a list."""
        chat_list_name: str = self._chat_list_name(chat_list=tdlib_request.get("chat_list"))
        loaded_chats: list[tuple[int, str]] = self.account.chat_titles_by_list.get(chat_list_name, [])[
            : self._loaded_chat_count_by_list.get(chat_list_name, 0)
        ]
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response={
                "@type": "chats",
                "total_count": len(loaded_chats),
                "chat_ids": [chat_id for chat_id, _title in loaded_chats][: int(str(tdlib_request["limit"]))],
            },
        )

    def _answer_chat(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Return a ``chat`` object, or 404 for an unknown chat."""
        chat_titles: dict[int, str] = {
            chat_id: title for chats in self.account.chat_titles_by_list.values() for chat_id, title in chats
        }
        chat_id: int = int(str(tdlib_request["chat_id"]))
        if chat_id not in chat_titles:
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=404, message="Chat not found"
            )
            return
        chat_messages: list[tuple[int, str]] = self.account.messages_by_chat_id.get(chat_id, [])
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response={
                "@type": "chat",
                "id": chat_id,
                "title": chat_titles[chat_id],
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": 7, "is_channel": chat_id < 0},
                "unread_count": 3,
                "last_message": (
                    self._build_message(
                        chat_id=chat_id, message_id=chat_messages[0][0], text=chat_messages[0][1]
                    )
                    if chat_messages
                    else None
                ),
            },
        )

    def _answer_local_chat_search(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Search chats already loaded locally."""
        loaded_chats: list[tuple[int, str]] = [
            chat
            for chat_list_name, chats in self.account.chat_titles_by_list.items()
            for chat in chats[: self._loaded_chat_count_by_list.get(chat_list_name, 0)]
        ]
        self._respond_matching_chats(client_id=client_id, tdlib_request=tdlib_request, chats=loaded_chats)

    def _answer_server_chat_search(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Search every chat known to the server."""
        all_chats: list[tuple[int, str]] = [
            chat for chats in self.account.chat_titles_by_list.values() for chat in chats
        ]
        self._respond_matching_chats(client_id=client_id, tdlib_request=tdlib_request, chats=all_chats)

    def _respond_matching_chats(
        self, *, client_id: int, tdlib_request: Mapping[str, object], chats: list[tuple[int, str]]
    ) -> None:
        """Respond with chat ids whose title contains the query."""
        query: str = str(tdlib_request["query"]).lower()
        matching_chat_ids: list[int] = [chat_id for chat_id, title in chats if query in title.lower()]
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response={"@type": "chats", "total_count": len(matching_chat_ids), "chat_ids": matching_chat_ids},
        )

    def _answer_chat_history(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Return history inclusive of ``from_message_id``; a positive offset is invalid in v1.8.0."""
        if tdlib_request.get("offset") != 0 or tdlib_request.get("only_local") is not False:
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=400, message="Bad offset"
            )
            return
        self._respond_inclusive_message_page(client_id=client_id, tdlib_request=tdlib_request, query="")

    def _answer_chat_message_search(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Search one chat inclusive of ``from_message_id`` with the v1.8.0 argument set."""
        if (
            tdlib_request.get("offset") != 0
            or tdlib_request.get("sender_id") is not None
            or tdlib_request.get("filter") is not None
            or tdlib_request.get("message_thread_id") != 0
        ):
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=400, message="Bad search"
            )
            return
        self._respond_inclusive_message_page(
            client_id=client_id, tdlib_request=tdlib_request, query=str(tdlib_request["query"])
        )

    def _respond_inclusive_message_page(
        self, *, client_id: int, tdlib_request: Mapping[str, object], query: str
    ) -> None:
        """Respond with newest-first messages whose id is at most ``from_message_id``."""
        chat_id: int = int(str(tdlib_request["chat_id"]))
        from_message_id: int = int(str(tdlib_request["from_message_id"]))
        page_limit: int = min(int(str(tdlib_request["limit"])), self.account.history_batch_size)
        matching_messages: list[dict[str, object]] = [
            self._build_message(chat_id=chat_id, message_id=message_id, text=text)
            for message_id, text in self.account.messages_by_chat_id.get(chat_id, [])
            if (from_message_id == 0 or message_id <= from_message_id) and query.lower() in text.lower()
        ][:page_limit]
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response={
                "@type": "messages",
                "total_count": len(matching_messages),
                "messages": matching_messages + [None],
            },
        )

    def _answer_global_message_search(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Search all chats newest first, continuing strictly after the (date, chat, message) cursor."""
        cursor_fields: tuple[object, ...] = (
            tdlib_request.get("offset_date"),
            tdlib_request.get("offset_chat_id"),
            tdlib_request.get("offset_message_id"),
        )
        if (
            not all(isinstance(cursor_field, int) for cursor_field in cursor_fields)
            or "offset" in tdlib_request
        ):
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=400, message="Bad cursor"
            )
            return
        query: str = str(tdlib_request["query"]).lower()
        offset_date, offset_chat_id, offset_message_id = (
            int(str(cursor_field)) for cursor_field in cursor_fields
        )
        ordered_messages: list[dict[str, object]] = sorted(
            (
                self._build_message(chat_id=chat_id, message_id=message_id, text=text)
                for chat_id, chat_messages in self.account.messages_by_chat_id.items()
                for message_id, text in chat_messages
                if query in text.lower()
            ),
            key=lambda message: (message["date"], message["chat_id"], message["id"]),
            reverse=True,
        )
        if offset_date:
            ordered_messages = [
                message
                for message in ordered_messages
                if (message["date"], message["chat_id"], message["id"])
                < (offset_date, offset_chat_id, offset_message_id)
            ]
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response={
                "@type": "messages",
                "total_count": len(ordered_messages),
                "messages": ordered_messages[: int(str(tdlib_request["limit"]))],
            },
        )

    def _answer_send_message(self, *, client_id: int, tdlib_request: Mapping[str, object]) -> None:
        """Validate the exact v1.8.0 sendMessage shape, then produce the scripted send outcome."""
        input_message_content: object = tdlib_request.get("input_message_content")
        if (
            set(tdlib_request) != _SEND_MESSAGE_KEYS
            or tdlib_request.get("message_thread_id") != 0
            or not isinstance(tdlib_request.get("reply_to_message_id"), int)
            or not isinstance(input_message_content, dict)
            or input_message_content.get("@type") != "inputMessageText"
            or not isinstance(input_message_content.get("text"), dict)
        ):
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=400, message="Bad request"
            )
            return
        chat_id: int = int(str(tdlib_request["chat_id"]))
        reply_to_message_id: int = int(str(tdlib_request["reply_to_message_id"]))
        text: str = str(input_message_content["text"]["text"])
        self._next_temporary_message_id += 1
        temporary_message: dict[str, object] = {
            **self._build_message(chat_id=chat_id, message_id=self._next_temporary_message_id, text=text),
            "reply_to_message_id": reply_to_message_id,
            "sending_state": {"@type": "messageSendingStatePending"},
        }
        final_message: dict[str, object] = {
            **temporary_message,
            "id": 900 + self._next_temporary_message_id - _TEMPORARY_MESSAGE_ID_BASE,
            "sending_state": None,
        }
        succeeded_update: dict[str, object] = {
            "@type": "updateMessageSendSucceeded",
            "message": final_message,
            "old_message_id": temporary_message["id"],
        }
        outcome: str = self.account.send_outcome
        if outcome == "rejected":
            self._respond_error(
                client_id=client_id, tdlib_request=tdlib_request, code=403, message="CHAT_WRITE_FORBIDDEN"
            )
            return
        if outcome == "no_response":
            return
        if outcome == "early_succeeded":
            self.push_update(client_id=client_id, update=succeeded_update)
        responses_by_outcome: dict[str, dict[str, object]] = {
            "immediate": final_message,
            "immediate_failed": {
                **temporary_message,
                "sending_state": {"@type": "messageSendingStateFailed", "error_code": 400},
            },
            "malformed": {"@type": "ok"},
            "unknown_state": {**temporary_message, "sending_state": {"@type": "messageSendingStateFuture"}},
        }
        self._respond(
            client_id=client_id,
            tdlib_request=tdlib_request,
            response=responses_by_outcome.get(outcome, temporary_message),
        )
        terminal_updates_by_outcome: dict[str, dict[str, object]] = {
            "pending_then_succeeded": succeeded_update,
            "pending_then_failed": {
                "@type": "updateMessageSendFailed",
                "message": temporary_message,
                "old_message_id": temporary_message["id"],
                "error_code": 400,
                "error_message": "PEER_FLOOD",
            },
            "pending_then_deleted": {
                "@type": "updateDeleteMessages",
                "chat_id": chat_id,
                "message_ids": [temporary_message["id"]],
                "is_permanent": True,
                "from_cache": False,
            },
        }
        if outcome in terminal_updates_by_outcome:
            self.push_update(client_id=client_id, update=terminal_updates_by_outcome[outcome])

    @staticmethod
    def _chat_list_name(*, chat_list: object) -> str:
        """Map a v1.8.0 ChatList object to the fake's list name, rejecting other shapes."""
        list_names: dict[str, str] = {"chatListMain": "main", "chatListArchive": "archive"}
        return list_names[str(chat_list["@type"])] if isinstance(chat_list, dict) else "invalid"

    @staticmethod
    def _build_message(*, chat_id: int, message_id: int, text: str) -> dict[str, object]:
        """Build a v1.8.0 ``message`` whose date increases with its id."""
        return {
            "@type": "message",
            "id": message_id,
            "chat_id": chat_id,
            "sender_id": {"@type": "messageSenderUser", "user_id": 77},
            "is_outgoing": False,
            "date": 1_700_000_000 + message_id % 1_000_000,
            "edit_date": 0,
            "reply_to_message_id": 0,
            "content": {
                "@type": "messageText",
                "text": {"@type": "formattedText", "text": text, "entities": []},
            },
        }
