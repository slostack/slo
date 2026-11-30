"""Strict Telegram Bot API input and result data for connector actions."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, StringConstraints, field_validator

_CHAT_USERNAME: re.Pattern[str] = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,31}$")

TelegramChatIdentifier = StrictInt | Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]


class TelegramBotInputDAO(BaseModel):
    """Reject unrecognized action arguments and prevent validated values from changing."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class TelegramBotResponseDAO(BaseModel):
    """Validate selected provider fields while tolerating additive Bot API response fields."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)


class TelegramGetChatInputDAO(TelegramBotInputDAO):
    """Select one known Telegram chat by its numeric id or public username."""

    chat_id: TelegramChatIdentifier = Field(
        description="Known Telegram chat id or @username; bots cannot enumerate arbitrary chats."
    )

    @field_validator("chat_id")
    @classmethod
    def _validate_chat_identifier(cls, value: int | str) -> int | str:
        """Reject zero ids and usernames outside Telegram's public username format."""
        if isinstance(value, int) and value == 0:
            raise ValueError("chat_id must not be zero")
        if isinstance(value, str) and not _CHAT_USERNAME.fullmatch(value):
            raise ValueError("chat_id must be a numeric id or @username")
        return value


class TelegramSendMessageInputDAO(TelegramBotInputDAO):
    """Describe a plain text message sent to a known chat."""

    chat_id: TelegramChatIdentifier = Field(description="Known Telegram chat id or @username.")
    text: str = Field(
        min_length=1, max_length=4096, description="Plain text to send without formatting entities."
    )

    @field_validator("chat_id")
    @classmethod
    def _validate_chat_identifier(cls, value: int | str) -> int | str:
        """Reject zero ids and usernames outside Telegram's public username format."""
        if isinstance(value, int) and value == 0:
            raise ValueError("chat_id must not be zero")
        if isinstance(value, str) and not _CHAT_USERNAME.fullmatch(value):
            raise ValueError("chat_id must be a numeric id or @username")
        return value

    @field_validator("text")
    @classmethod
    def _validate_visible_text(cls, value: str) -> str:
        """Reject whitespace-only messages while preserving the exact text to send."""
        if not value.strip():
            raise ValueError("text must not be blank")
        return value


class TelegramReplyMessageInputDAO(TelegramSendMessageInputDAO):
    """Describe a plain text reply to a known message in a known chat."""

    reply_to_message_id: StrictInt = Field(ge=1, description="Message id that the new message replies to.")


class TelegramBotIdentityDAO(TelegramBotResponseDAO):
    """Validated identity returned by Telegram getMe for one bot account."""

    id: StrictInt = Field(gt=0, description="Telegram Bot numeric account id.")
    is_bot: Literal[True] = Field(description="Whether Telegram identifies this account as a bot.")
    first_name: StrictStr = Field(min_length=1, description="Bot display name returned by getMe.")
    username: StrictStr | None = Field(
        default=None, description="Public Bot username, when configured by BotFather."
    )


class TelegramChatResultDAO(TelegramBotResponseDAO):
    """A known Bot API chat with only safe identification and display fields."""

    id: StrictInt = Field(description="Telegram chat id.")
    type: Literal["private", "group", "supergroup", "channel"] = Field(description="Telegram chat kind.")
    title: str | None = Field(default=None, description="Group or channel title, when supplied.")
    username: str | None = Field(default=None, description="Public @username, when supplied.")
    first_name: str | None = Field(default=None, description="Private chat first name, when supplied.")
    last_name: str | None = Field(default=None, description="Private chat last name, when supplied.")


class TelegramMessageResultDAO(TelegramBotResponseDAO):
    """An accepted text message returned by Telegram Bot API."""

    message_id: StrictInt = Field(ge=1, description="Server-assigned message id in the chat.")
    chat: TelegramChatResultDAO = Field(description="Chat that accepted the message.")
    date: StrictInt = Field(ge=0, description="Telegram server timestamp in Unix seconds.")
    text: str | None = Field(default=None, description="Accepted plain text, when echoed by the Bot API.")


class TelegramGetChatDataDAO(TelegramBotResponseDAO):
    """Structured output for one explicitly selected Bot API chat."""

    chat: TelegramChatResultDAO = Field(description="Known chat details returned by getChat.")
    capability_note: str = Field(
        description="Explains that Bot API access is limited to chats known to this bot."
    )


class TelegramSendMessageDataDAO(TelegramBotResponseDAO):
    """Structured output for one accepted send or reply with reconciliation identifiers."""

    message: TelegramMessageResultDAO = Field(description="Telegram's accepted message response.")
    reconciliation_ids: dict[str, str] = Field(
        description="Chat id and accepted server message id for message reconciliation."
    )


__all__ = [
    "TelegramBotIdentityDAO",
    "TelegramChatIdentifier",
    "TelegramChatResultDAO",
    "TelegramGetChatDataDAO",
    "TelegramGetChatInputDAO",
    "TelegramMessageResultDAO",
    "TelegramReplyMessageInputDAO",
    "TelegramSendMessageDataDAO",
    "TelegramSendMessageInputDAO",
]
