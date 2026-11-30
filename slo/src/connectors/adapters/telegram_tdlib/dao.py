"""Typed Telegram action arguments, normalized TDLib v1.8.0 results and authorization states."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Final, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from src.connectors.dao import ConfirmationPreviewFieldDAO

TDLIB_INT32_MAX: Final[int] = 2_147_483_647
TDLIB_INT53_MIN: Final[int] = -(2**53 - 1)
TDLIB_INT53_MAX: Final[int] = 2**53 - 1
_PASSWORD_HINT_MAX_CHARS: Final[int] = 64
_MESSAGE_PREVIEW_MAX_CHARS: Final[int] = 200
_CONTROL_CHARS_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")

TelegramChatListName = Literal["main", "archive"]
TelegramChatTypeName = Literal["private", "basic_group", "supergroup", "channel", "secret", "unknown"]
TelegramMediaKind = Literal[
    "text", "photo", "video", "document", "audio", "voice_note", "animation", "sticker", "unsupported"
]

_MEDIA_KIND_BY_CONTENT_TYPE: Final[dict[str, TelegramMediaKind]] = {
    "messageText": "text",
    "messagePhoto": "photo",
    "messageVideo": "video",
    "messageDocument": "document",
    "messageAudio": "audio",
    "messageVoiceNote": "voice_note",
    "messageAnimation": "animation",
    "messageSticker": "sticker",
}
_CHAT_TYPE_BY_TDLIB_TYPE: Final[dict[str, TelegramChatTypeName]] = {
    "chatTypePrivate": "private",
    "chatTypeBasicGroup": "basic_group",
    "chatTypeSupergroup": "supergroup",
    "chatTypeSecret": "secret",
}


def _utc_from_unix(*, unix_seconds: int) -> datetime:
    """Convert a TDLib Unix timestamp into an aware UTC datetime."""
    return datetime.fromtimestamp(unix_seconds, tz=timezone.utc)


def _strip_non_empty(*, value: str, field_name: str) -> str:
    """Return stripped text or reject a blank value without echoing it."""
    cleaned_value: str = value.strip()
    if not cleaned_value:
        raise ValueError(f"{field_name} must be non-empty")
    return cleaned_value


def _build_preview_field(*, label: str, value: object) -> ConfirmationPreviewFieldDAO:
    """Build one labelled confirmation field from a non-secret argument value."""
    return ConfirmationPreviewFieldDAO(label=label, value=str(value))


def _build_send_message_request(
    *, chat_id: int, reply_to_message_id: int, text: str, disable_notification: bool
) -> dict[str, object]:
    """Build the exact pinned v1.8.0 ``sendMessage`` request (``reply_to_message_id``, not ``reply_to``)."""
    return {
        "@type": "sendMessage",
        "chat_id": chat_id,
        "message_thread_id": 0,
        "reply_to_message_id": reply_to_message_id,
        "options": {
            "@type": "messageSendOptions",
            "disable_notification": disable_notification,
            "from_background": False,
            "scheduling_state": None,
        },
        "reply_markup": None,
        "input_message_content": {
            "@type": "inputMessageText",
            "text": {"@type": "formattedText", "text": text, "entities": []},
            "disable_web_page_preview": False,
            "clear_draft": False,
        },
    }


def _find_message_text(*, message_content: Mapping[str, object]) -> Optional[str]:
    """Return a message's plain text or media caption, when TDLib supplies one."""
    formatted_text: object = message_content.get("text") or message_content.get("caption")
    if not isinstance(formatted_text, Mapping):
        return None
    text: object = formatted_text.get("text")
    return text if isinstance(text, str) and text else None


class TelegramListChatsArgsDAO(BaseModel):
    """READ (telegram.read) — list chats from main or archive via bounded loadChats + getChats."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    limit: StrictInt = Field(default=20, ge=1, le=100, description="Maximum number of chats to return.")
    chat_list: TelegramChatListName = Field(default="main", description="Telegram chat list to read.")

    def build_confirmation_preview_fields(self) -> tuple[ConfirmationPreviewFieldDAO, ...]:
        """Describe what a confirmed read will list."""
        return (
            _build_preview_field(label="Chat List", value=self.chat_list),
            _build_preview_field(label="Limit", value=self.limit),
        )


class TelegramSearchChatsArgsDAO(BaseModel):
    """READ (telegram.read) — search local known chats then server chats, deduplicated in order."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    query: str = Field(min_length=1, max_length=200, description="Chat title or username search text.")
    limit: StrictInt = Field(default=20, ge=1, le=100, description="Maximum number of chats to return.")

    def build_confirmation_preview_fields(self) -> tuple[ConfirmationPreviewFieldDAO, ...]:
        """Describe what a confirmed chat search will look for."""
        return (
            _build_preview_field(label="Query", value=self.query),
            _build_preview_field(label="Limit", value=self.limit),
        )

    @field_validator("query")
    @classmethod
    def _strip_query(cls, value: str) -> str:
        """Require non-blank search text."""
        return _strip_non_empty(value=value, field_name="query")


class TelegramGetChatMessagesArgsDAO(BaseModel):
    """READ (telegram.read) — reverse-chronological history with exclusive from_message_id continuation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    chat_id: StrictInt = Field(
        ge=TDLIB_INT53_MIN, le=TDLIB_INT53_MAX, description="Telegram chat identifier."
    )
    limit: StrictInt = Field(default=20, ge=1, le=100, description="Maximum number of messages to return.")
    from_message_id: StrictInt = Field(
        default=0,
        ge=0,
        le=TDLIB_INT53_MAX,
        description="Return messages strictly older than this message id; 0 starts at the newest message.",
    )

    def build_confirmation_preview_fields(self) -> tuple[ConfirmationPreviewFieldDAO, ...]:
        """Describe which chat history page a confirmed read will return."""
        return (
            _build_preview_field(label="Chat ID", value=self.chat_id),
            _build_preview_field(label="Limit", value=self.limit),
            _build_preview_field(label="From Message ID", value=self.from_message_id),
        )


class TelegramSearchMessagesArgsDAO(BaseModel):
    """READ (telegram.read) — search one chat (searchChatMessages) or all chats (searchMessages)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    query: str = Field(min_length=1, max_length=200, description="Message text search query.")
    chat_id: Optional[StrictInt] = Field(
        default=None,
        ge=TDLIB_INT53_MIN,
        le=TDLIB_INT53_MAX,
        description="Chat to search; absent searches all chats.",
    )
    chat_list: Optional[TelegramChatListName] = Field(
        default=None, description="Chat list restricting a global search; not allowed with chat_id."
    )
    limit: StrictInt = Field(default=20, ge=1, le=100, description="Maximum number of messages to return.")
    from_message_id: StrictInt = Field(
        default=0,
        ge=0,
        le=TDLIB_INT53_MAX,
        description="Chat-scoped cursor: return messages strictly older than this message id.",
    )
    offset_date: StrictInt = Field(
        default=0, ge=0, le=TDLIB_INT32_MAX, description="Global-search cursor date from a previous page."
    )
    offset_chat_id: StrictInt = Field(
        default=0,
        ge=TDLIB_INT53_MIN,
        le=TDLIB_INT53_MAX,
        description="Global-search cursor chat id from a previous page.",
    )
    offset_message_id: StrictInt = Field(
        default=0,
        ge=0,
        le=TDLIB_INT53_MAX,
        description="Global-search cursor message id from a previous page.",
    )

    @field_validator("query")
    @classmethod
    def _strip_query(cls, value: str) -> str:
        """Require non-blank search text."""
        return _strip_non_empty(value=value, field_name="query")

    @model_validator(mode="after")
    def _validate_mode_cursor_fields(self) -> "TelegramSearchMessagesArgsDAO":
        """Reject cursor fields that belong to the other search mode."""
        if self.chat_id is not None:
            if self.chat_list is not None:
                raise ValueError("chat_list cannot be combined with chat_id")
            if self.offset_date != 0 or self.offset_chat_id != 0 or self.offset_message_id != 0:
                raise ValueError("global offset_* cursors cannot be combined with chat_id")
            return self
        if self.from_message_id != 0:
            raise ValueError("from_message_id requires chat_id")
        return self

    def build_confirmation_preview_fields(self) -> tuple[ConfirmationPreviewFieldDAO, ...]:
        """Describe the search mode, target and cursor of a confirmed message search."""
        search_target: ConfirmationPreviewFieldDAO = (
            _build_preview_field(label="Chat ID", value=self.chat_id)
            if self.chat_id is not None
            else _build_preview_field(label="Chat List", value=self.chat_list or "all")
        )
        return (
            _build_preview_field(label="Query", value=self.query),
            search_target,
            _build_preview_field(label="Limit", value=self.limit),
            _build_preview_field(
                label="Cursor",
                value=(
                    f"from_message_id={self.from_message_id}"
                    if self.chat_id is not None
                    else f"offset={self.offset_date}/{self.offset_chat_id}/{self.offset_message_id}"
                ),
            ),
        )


class TelegramSendMessageArgsDAO(BaseModel):
    """MUTATING (telegram.send) — confirmed text send via v1.8.0 sendMessage."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    chat_id: StrictInt = Field(
        ge=TDLIB_INT53_MIN, le=TDLIB_INT53_MAX, description="Telegram chat identifier."
    )
    text: str = Field(min_length=1, max_length=4096, description="Plain message text sent verbatim.")
    disable_notification: StrictBool = Field(
        default=False, description="Whether recipients receive the message silently."
    )

    @field_validator("text")
    @classmethod
    def _require_visible_text(cls, value: str) -> str:
        """Reject blank text while preserving the exact text that will be sent."""
        _strip_non_empty(value=value, field_name="text")
        return value

    def build_confirmation_preview_fields(self) -> tuple[ConfirmationPreviewFieldDAO, ...]:
        """Describe the target of a confirmed send; the text is shown as its own content section."""
        return (
            _build_preview_field(label="Chat ID", value=self.chat_id),
            _build_preview_field(label="Disable Notification", value=self.disable_notification),
        )

    def build_send_message_request(self) -> dict[str, object]:
        """Build the frozen v1.8.0 ``sendMessage`` request transmitted verbatim after confirmation."""
        return _build_send_message_request(
            chat_id=self.chat_id,
            reply_to_message_id=0,
            text=self.text,
            disable_notification=self.disable_notification,
        )

    def build_audit_summary(self) -> str:
        """Summarize the send for the audit log without its text."""
        return f"Send Telegram message to chat {self.chat_id}"


class TelegramReplyMessageArgsDAO(BaseModel):
    """MUTATING (telegram.send) — confirmed reply via v1.8.0 sendMessage(reply_to_message_id)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    chat_id: StrictInt = Field(
        ge=TDLIB_INT53_MIN, le=TDLIB_INT53_MAX, description="Telegram chat identifier."
    )
    reply_to_message_id: StrictInt = Field(
        ge=1, le=TDLIB_INT53_MAX, description="Server message id that this message replies to."
    )
    text: str = Field(min_length=1, max_length=4096, description="Plain reply text sent verbatim.")
    disable_notification: StrictBool = Field(
        default=False, description="Whether recipients receive the reply silently."
    )

    @field_validator("text")
    @classmethod
    def _require_visible_text(cls, value: str) -> str:
        """Reject blank text while preserving the exact text that will be sent."""
        _strip_non_empty(value=value, field_name="text")
        return value

    def build_confirmation_preview_fields(self) -> tuple[ConfirmationPreviewFieldDAO, ...]:
        """Describe the target of a confirmed reply; the text is shown as its own content section."""
        return (
            _build_preview_field(label="Chat ID", value=self.chat_id),
            _build_preview_field(label="Reply To Message ID", value=self.reply_to_message_id),
            _build_preview_field(label="Disable Notification", value=self.disable_notification),
        )

    def build_send_message_request(self) -> dict[str, object]:
        """Build the frozen v1.8.0 ``sendMessage`` reply request transmitted verbatim after confirmation."""
        return _build_send_message_request(
            chat_id=self.chat_id,
            reply_to_message_id=self.reply_to_message_id,
            text=self.text,
            disable_notification=self.disable_notification,
        )

    def build_audit_summary(self) -> str:
        """Summarize the reply for the audit log without its text."""
        return f"Reply in Telegram chat {self.chat_id} to message {self.reply_to_message_id}"


class TelegramMessageItemDAO(BaseModel):
    """Normalized TDLib message (sender_id is 'user:<id>', 'chat:<id>' or 'unknown')."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    chat_id: int = Field(description="Chat containing the message.")
    message_id: int = Field(description="Server message identifier.")
    sender_id: str = Field(description="Sender as 'user:<id>', 'chat:<id>' or 'unknown'.")
    is_outgoing: bool = Field(description="Whether the connected account sent the message.")
    sent_at: datetime = Field(description="Aware UTC send time.")
    edited_at: Optional[datetime] = Field(default=None, description="Aware UTC edit time, when edited.")
    reply_to_message_id: Optional[int] = Field(
        default=None, description="Replied-to message id, when a reply."
    )
    text: Optional[str] = Field(default=None, description="Message text or media caption.")
    media_kind: TelegramMediaKind = Field(description="Normalized message content kind.")

    @classmethod
    def from_tdlib_message(cls, *, message: Mapping[str, object]) -> "TelegramMessageItemDAO":
        """Normalize one TDLib v1.8.0 ``message`` object.

        Args:
            message (Mapping[str, object]): TDLib ``message`` JSON object.

        Returns:
            TelegramMessageItemDAO: Normalized message item.
        """
        message_content: Mapping[str, object] = cls._content_of(message=message)
        edit_date: object = message.get("edit_date")
        reply_to_message_id: object = message.get("reply_to_message_id")
        return cls(
            chat_id=int(str(message["chat_id"])),
            message_id=int(str(message["id"])),
            sender_id=cls._build_sender_id(sender=message.get("sender_id")),
            is_outgoing=bool(message.get("is_outgoing", False)),
            sent_at=_utc_from_unix(unix_seconds=int(str(message["date"]))),
            edited_at=(
                _utc_from_unix(unix_seconds=edit_date) if isinstance(edit_date, int) and edit_date else None
            ),
            reply_to_message_id=(
                reply_to_message_id if isinstance(reply_to_message_id, int) and reply_to_message_id else None
            ),
            text=_find_message_text(message_content=message_content),
            media_kind=_MEDIA_KIND_BY_CONTENT_TYPE.get(str(message_content.get("@type")), "unsupported"),
        )

    @staticmethod
    def _content_of(*, message: Mapping[str, object]) -> Mapping[str, object]:
        """Return the message content object, or an empty mapping when TDLib omitted it."""
        message_content: object = message.get("content")
        return message_content if isinstance(message_content, Mapping) else {}

    @staticmethod
    def _build_sender_id(*, sender: object) -> str:
        """Format a TDLib MessageSender as a stable typed identifier."""
        if not isinstance(sender, Mapping):
            return "unknown"
        if sender.get("@type") == "messageSenderUser":
            return f"user:{sender.get('user_id')}"
        if sender.get("@type") == "messageSenderChat":
            return f"chat:{sender.get('chat_id')}"
        return "unknown"


class TelegramChatSummaryDAO(BaseModel):
    """Normalized TDLib chat summary (chatTypeSupergroup.is_channel=True maps to 'channel')."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    chat_id: int = Field(description="Telegram chat identifier.")
    title: str = Field(description="Chat title shown in Telegram.")
    chat_type: TelegramChatTypeName = Field(description="Normalized chat kind.")
    unread_count: int = Field(default=0, description="Unread message count.")
    last_message_id: Optional[int] = Field(default=None, description="Newest message id, when known.")
    last_message_at: Optional[datetime] = Field(default=None, description="Aware UTC newest message time.")
    last_message_preview: Optional[str] = Field(
        default=None, description="Newest message text or caption truncated to 200 characters."
    )

    @classmethod
    def from_tdlib_chat(cls, *, chat: Mapping[str, object]) -> "TelegramChatSummaryDAO":
        """Normalize one TDLib v1.8.0 ``chat`` object.

        Args:
            chat (Mapping[str, object]): TDLib ``chat`` JSON object.

        Returns:
            TelegramChatSummaryDAO: Normalized chat summary.
        """
        last_message: object = chat.get("last_message")
        last_message_item: Optional[TelegramMessageItemDAO] = (
            TelegramMessageItemDAO.from_tdlib_message(message=last_message)
            if isinstance(last_message, Mapping)
            else None
        )
        unread_count: object = chat.get("unread_count")
        return cls(
            chat_id=int(str(chat["id"])),
            title=str(chat.get("title", "")),
            chat_type=cls._build_chat_type(chat_type=chat.get("type")),
            unread_count=unread_count if isinstance(unread_count, int) else 0,
            last_message_id=last_message_item.message_id if last_message_item else None,
            last_message_at=last_message_item.sent_at if last_message_item else None,
            last_message_preview=(
                last_message_item.text[:_MESSAGE_PREVIEW_MAX_CHARS]
                if last_message_item and last_message_item.text
                else None
            ),
        )

    @staticmethod
    def _build_chat_type(*, chat_type: object) -> TelegramChatTypeName:
        """Map a TDLib ChatType constructor, distinguishing channels from supergroups."""
        if not isinstance(chat_type, Mapping):
            return "unknown"
        if chat_type.get("@type") == "chatTypeSupergroup" and chat_type.get("is_channel") is True:
            return "channel"
        return _CHAT_TYPE_BY_TDLIB_TYPE.get(str(chat_type.get("@type")), "unknown")


class TelegramListChatsResultDAO(BaseModel):
    """Bounded chat list result; partial=True when the load ceiling is reached before limit or 404."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    chat_list: TelegramChatListName = Field(description="Chat list that was read.")
    chats: tuple[TelegramChatSummaryDAO, ...] = Field(description="Chats in Telegram list order.")
    partial: bool = Field(default=False, description="Whether the bounded load ceiling cut the result short.")
    exhausted: bool = Field(default=False, description="Whether TDLib reported every chat as loaded.")


class TelegramSearchChatsResultDAO(BaseModel):
    """Deduplicated local-then-server chat search result."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    query: str = Field(description="Search text that produced the result.")
    chats: tuple[TelegramChatSummaryDAO, ...] = Field(description="Local matches first, then server matches.")


class TelegramGetMessagesResultDAO(BaseModel):
    """One page of chat history and its exclusive continuation cursor."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    chat_id: int = Field(description="Chat whose history was read.")
    messages: tuple[TelegramMessageItemDAO, ...] = Field(description="Messages, newest first.")
    next_from_message_id: Optional[int] = Field(
        default=None, description="Cursor for the next older page, or absent on an empty page."
    )


class TelegramSearchMessagesResultDAO(BaseModel):
    """One page of message search results with the cursor of its search mode."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    query: str = Field(description="Search text that produced the result.")
    chat_id: Optional[int] = Field(default=None, description="Searched chat, or absent for a global search.")
    messages: tuple[TelegramMessageItemDAO, ...] = Field(description="Matching messages, newest first.")
    next_from_message_id: Optional[int] = Field(
        default=None, description="Chat-scoped cursor for the next page."
    )
    next_offset_date: Optional[int] = Field(default=None, description="Global cursor date for the next page.")
    next_offset_chat_id: Optional[int] = Field(
        default=None, description="Global cursor chat id for the next page."
    )
    next_offset_message_id: Optional[int] = Field(
        default=None, description="Global cursor message id for the next page."
    )


class TelegramSentMessageDAO(BaseModel):
    """Server-accepted terminal send (not a read receipt); message_id is always the final server id."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    chat_id: int = Field(description="Chat that received the message.")
    message_id: int = Field(description="Final server message identifier.")
    sent_at: datetime = Field(description="Aware UTC server send time.")
    reply_to_message_id: Optional[int] = Field(
        default=None, description="Replied-to message id, when a reply."
    )
    delivery_status: Literal["sent"] = Field(default="sent", description="Server acceptance state.")

    @classmethod
    def from_tdlib_message(cls, *, message: Mapping[str, object]) -> "TelegramSentMessageDAO":
        """Build the result from a server-accepted TDLib ``message`` object.

        Args:
            message (Mapping[str, object]): Final ``message`` whose id is a server id.

        Returns:
            TelegramSentMessageDAO: Server-accepted send result.
        """
        reply_to_message_id: object = message.get("reply_to_message_id")
        return cls(
            chat_id=int(str(message["chat_id"])),
            message_id=int(str(message["id"])),
            sent_at=_utc_from_unix(unix_seconds=int(str(message["date"]))),
            reply_to_message_id=(
                reply_to_message_id if isinstance(reply_to_message_id, int) and reply_to_message_id else None
            ),
        )


class TelegramReadResultDAO(BaseModel):
    """One read action's JSON result with its operator summary and safe warnings."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    summary: str = Field(max_length=512, description="Short operator-facing description of the read.")
    data: dict[str, object] = Field(description="JSON-mode dump of the action's typed result DAO.")
    warnings: tuple[str, ...] = Field(default=(), description="Safe warnings, such as skipped chats.")


class TdlibAuthStateDAO(BaseModel):
    """Normalized TDLib AuthorizationState with a sanitized password hint."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    state_type: str = Field(description="TDLib AuthorizationState constructor name.")
    is_encrypted: Optional[bool] = Field(
        default=None, description="Whether the local TDLib database is already encrypted."
    )
    password_hint: Optional[str] = Field(
        default=None,
        max_length=_PASSWORD_HINT_MAX_CHARS,
        description="2FA hint without control characters, truncated to 64 characters.",
    )

    @classmethod
    def from_tdlib_state(cls, *, authorization_state: Mapping[str, object]) -> "TdlibAuthStateDAO":
        """Normalize a TDLib AuthorizationState object.

        Args:
            authorization_state (Mapping[str, object]): TDLib ``AuthorizationState`` JSON object.

        Returns:
            TdlibAuthStateDAO: The state type, encryption flag and sanitized hint.
        """
        is_encrypted: object = authorization_state.get("is_encrypted")
        password_hint: object = authorization_state.get("password_hint")
        return cls(
            state_type=str(authorization_state.get("@type", "")),
            is_encrypted=is_encrypted if isinstance(is_encrypted, bool) else None,
            password_hint=(
                _CONTROL_CHARS_RE.sub("", password_hint)[:_PASSWORD_HINT_MAX_CHARS] or None
                if isinstance(password_hint, str)
                else None
            ),
        )
