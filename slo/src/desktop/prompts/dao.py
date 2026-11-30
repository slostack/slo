"""Desktop prompt DAOs: the text a desktop may send and the receipt it gets back (113.a.2.2 §4.1, §5.2, §5.4)."""

from __future__ import annotations

from typing import Annotated, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from src.channels.dao import ChannelMessageDAO

__all__ = ["MAX_PROMPT_CHARS", "PromptReceiptDAO", "PromptReceiptState", "PromptTextDAO"]

MAX_PROMPT_CHARS: int = 65_536
"""Longest prompt text in characters, counted after trimming; the same bound a channel row allows."""

PromptReceiptState = Literal["queued", "accepted", "answered", "cancelled"]
"""Where one desktop prompt stands: waiting, taken by the agent, answered, or cancelled before it ran."""


class PromptTextDAO(BaseModel):
    """Prompt text as the desktop sends it: trimmed, then 1 to MAX_PROMPT_CHARS characters.

    Validation failures are reported by the sender as ``invalid_prompt``.
    """

    model_config = ConfigDict(frozen=True)

    text: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_PROMPT_CHARS),
    ] = Field(description="Prompt text without surrounding whitespace; stored as the row's contents.")


class PromptReceiptDAO(BaseModel):
    """The desktop's view of one prompt it sent. Derived from the channel row, never stored."""

    model_config = ConfigDict(frozen=True)

    client_message_id: UUID = Field(description="Renderer-generated id; equals the channel row id.")
    session_id: str = Field(description="Recipient session id.")
    state: PromptReceiptState = Field(description="Queued, accepted, answered or cancelled.")
    message_index: int = Field(
        ge=1,
        description="Position of the prompt in the session's channel conversation, starting at 1.",
    )
    cancel_reason: Optional[str] = Field(
        default=None,
        description="Why the prompt was cancelled, e.g. 'operator'; set only when state is cancelled.",
    )

    @classmethod
    def from_row(cls, *, channel_message: ChannelMessageDAO, has_reply: bool) -> "PromptReceiptDAO":
        """Derive the receipt of one prompt row from its state and whether its reply exists.

        WHAT: Copies the row's identity and index, then takes the state from the first
            matching rule: cancelled, answered, accepted, otherwise queued.
        WHO: DesktopPromptSender after it looks up the reply row for the prompt.
        WHEN: On every send, resend and receipt read. The receipt is never stored.

        Args:
            channel_message (ChannelMessageDAO): The prompt row the desktop user sent.
            has_reply (bool): Whether the reply row that answers this prompt is stored.

        Returns:
            PromptReceiptDAO: The receipt for the row's current state.
        """
        is_cancelled: bool = channel_message.cancelled_at is not None
        return cls(
            client_message_id=channel_message.id,
            session_id=str(channel_message.recipient_id),
            state=_receipt_state(channel_message=channel_message, has_reply=has_reply),
            message_index=channel_message.message_index,
            cancel_reason=channel_message.cancel_reason if is_cancelled else None,
        )


def _receipt_state(*, channel_message: ChannelMessageDAO, has_reply: bool) -> PromptReceiptState:
    """Return the receipt state of a prompt row using the first matching rule.

    Args:
        channel_message (ChannelMessageDAO): The prompt row.
        has_reply (bool): Whether the row's reply is stored.

    Returns:
        PromptReceiptState: cancelled, answered, accepted or queued.
    """
    if channel_message.cancelled_at is not None:
        return "cancelled"
    if has_reply:
        return "answered"
    if channel_message.accepted_at is not None:
        return "accepted"
    return "queued"
