"""Channel domain DAOs (108.1; model rule: overview §3.0).

Every attribute of every model carries ``Field(..., description="…")``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Final, Literal, Optional
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.agents.model_catalog.dao import ReasoningLevel

__all__ = [
    "AttachmentDAO",
    "ChannelDAO",
    "InboundTextDAO",
    "SentMessageRowDAO",
    "ChannelKind",
    "ChannelMessageDAO",
    "MessageType",
    "NewMessageDAO",
    "ParticipantDAO",
    "ParticipantKind",
    "SETTINGS_COALESCE_KEY",
    "SessionSettingsChangeDAO",
    "SessionSettingsDAO",
    "utc_now",
]

ChannelKind = Literal["tui", "cli", "telegram", "desktop", "http", "scheduler", "agent"]
"""Platform types a channel can connect (overview §2.1)."""

ParticipantKind = Literal["user", "agent", "system"]
"""Who sends or receives: a human through one channel, one Slo session, or a system sender."""

MessageType = Literal["prompt", "note", "notice", "reply", "configure", "configured"]
"""What the recipient should do with a message (overview §3.2).

``configure`` is a settings request from the desktop; ``configured`` is the
owner's settings record (113.a.2.5 §2.5). Agents never send either.
"""

SETTINGS_COALESCE_KEY: Final[str] = "settings"
"""Coalesce key of settings requests: a newer pending request supersedes an older one."""


def utc_now() -> datetime:
    """Return the current UTC time as a timezone-aware datetime."""
    return datetime.now(timezone.utc)


class ChannelDAO(BaseModel):
    """One platform connection registered in the queue database."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(description="Unique id of this platform connection.")
    kind: ChannelKind = Field(description="Type of platform this channel connects.")
    name: str = Field(description="Human-readable label, e.g. 'tui@host'.")
    created_at: datetime = Field(description="UTC time the channel was first registered.")
    last_seen_at: datetime = Field(description="UTC time of the adapter's latest heartbeat.")


class ParticipantDAO(BaseModel):
    """Anyone who sends or receives messages: a user, an agent session, or a system sender."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(description="Unique participant id; equals the session id for agents.")
    kind: ParticipantKind = Field(
        description="Whether this is a human user, a Slo agent session, or a system sender."
    )
    name: str = Field(description="Display name copied into messages as sender/recipient name.")
    channel_id: Optional[UUID] = Field(description="Channel a user or system talks through; None for agents.")
    external_ref: Optional[str] = Field(
        description="Platform-side identity, e.g. a Telegram user id; unique per channel."
    )
    status: Literal["open", "closed"] = Field(
        description="Whether this participant can currently receive messages."
    )
    last_seen_at: datetime = Field(description="UTC time of the latest heartbeat or activity.")
    created_at: datetime = Field(description="UTC time the participant was registered.")
    durable_inbox: bool = Field(
        default=False,
        description=(
            "True for an interactive session's agent: while closed it still admits rows from "
            "other agents and systems, which wait until the session opens again (108.3 §6). "
            "False for finished agents such as workflows and children, which refuse sends once closed."
        ),
    )

    @property
    def is_operator(self) -> bool:
        """Return whether this participant is an operator (a human user).

        Every ``user`` participant is the operator, whichever channel it talks
        through (108.4 §2: a user may message any open agent). Agents and
        system senders are non-operators (108.3 §6).

        Returns:
            bool: ``True`` for ``user`` participants.
        """
        return self.kind == "user"

    def conversation_session_id(self, *, sender: "ParticipantDAO") -> UUID:
        """Choose the agent conversation for a message from ``sender``.

        An agent recipient owns inbound and agent-to-agent conversations. When
        there is no agent recipient, the sending agent owns outbound replies;
        user-to-user messages remain attached to the recipient.

        Args:
            sender (ParticipantDAO): Participant sending the message.

        Returns:
            UUID: The session id whose message index orders this conversation.
        """
        if self.kind == "agent" or sender.kind != "agent":
            return self.id
        return sender.id

    def admits_message_from(self, *, sender: "ParticipantDAO") -> bool:
        """Return whether this recipient admits a new row from ``sender`` now.

        The single closed-inbox rule shared by admission (insert), closure
        (which pending rows survive) and recovery (which survivors pause the
        poller): an open participant or a non-agent admits everyone; a closed
        agent admits only non-operator senders, and only when it keeps a
        durable inbox (an interactive session, 108.3 §6). A closed workflow or
        child admits nobody.

        Args:
            sender (ParticipantDAO): The participant sending the row.

        Returns:
            bool: ``True`` when the row may be inserted (or stay pending).
        """
        if self.kind != "agent" or self.status == "open":
            return True
        return self.durable_inbox and not sender.is_operator


class NewMessageDAO(BaseModel):
    """What a sender supplies to enqueue one message."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(
        default_factory=uuid4,
        description="Message id; a sender may fix it so retries are idempotent.",
    )
    sender_id: UUID = Field(description="Participant sending the message.")
    recipient_id: UUID = Field(description="Participant that should receive the message.")
    message_contents: str = Field(
        min_length=1,
        max_length=65_536,
        description="Message text, at most 64 KiB.",
    )
    message_type: MessageType = Field(
        default="prompt",
        description="What the recipient should do with it (overview §3.2).",
    )
    in_reply_to_id: Optional[UUID] = Field(
        default=None,
        description="Id of the message this one answers, if any.",
    )
    channel_id: Optional[UUID] = Field(
        default=None,
        description="Channel the message was sent from; used to route replies.",
    )
    force: bool = Field(
        default=False,
        description="True sets forced_at so the message enters the current run (108.2).",
    )
    coalesce_key: Optional[str] = Field(
        default=None,
        description="Key under which a newer pending message replaces an older one (108.3).",
    )
    sent_at: datetime = Field(
        default_factory=utc_now,
        description="UTC time on the sender's clock when it was sent.",
    )


class SentMessageRowDAO(BaseModel):
    """One composer list row: a message you sent and its derived state (108.3 §4)."""

    model_config = ConfigDict(frozen=True)

    message_id: UUID = Field(description="Id of the message you sent.")
    preview: str = Field(max_length=80, description="First 80 characters of the message.")
    forced: bool = Field(description="Whether it was sent forced (Ctrl+Enter).")
    state: Literal["queued", "accepted", "cancelled"] = Field(
        description="Delivery state derived from accepted_at / cancelled_at."
    )
    reply_preview: Optional[str] = Field(
        default=None,
        description="First 80 characters of the reply, once one exists.",
    )
    cancel_reason: Optional[str] = Field(
        default=None,
        description="Why the row was cancelled, e.g. 'recipient_closed' or 'aborted'; None unless cancelled.",
    )


class InboundTextDAO(BaseModel):
    """What an external adapter hands the adapter host for one platform message (108.5 §4)."""

    model_config = ConfigDict(frozen=True)

    external_user_ref: str = Field(
        min_length=1,
        description="Platform-side user identity, e.g. a Telegram user id.",
    )
    display_name: str = Field(min_length=1, description="Name to register for the user.")
    text: str = Field(min_length=1, description="Raw text the user sent, including adapter commands.")
    force: bool = Field(
        default=False,
        description="Send forced into the attached agent's current run.",
    )
    external_message_ref: Optional[str] = Field(
        default=None,
        description=(
            "Platform-side message identity, e.g. a Telegram update id. When set the queue row id "
            "is derived from it, so a platform redelivery after a crash creates no second row."
        ),
    )


class AttachmentDAO(BaseModel):
    """Which agent one platform user is talking to through one channel (108.5 §4)."""

    model_config = ConfigDict(frozen=True)

    channel_id: UUID = Field(description="Channel the user talks through.")
    participant_id: UUID = Field(description="Platform user this attachment belongs to.")
    agent_id: Optional[UUID] = Field(description="Agent the user is talking to; None when detached.")
    updated_at: datetime = Field(description="UTC time of the last /attach or /detach.")


class ChannelMessageDAO(BaseModel):
    """One stored queue row, all columns (overview §3.1)."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(description="Unique message id.")
    agent_session_id: UUID = Field(description="Conversation the row belongs to (overview §2.4).")
    sender_id: UUID = Field(description="Participant that sent the message.")
    sender_name: str = Field(description="Sender's display name at send time.")
    recipient_id: UUID = Field(description="Participant that receives the message.")
    recipient_name: str = Field(description="Recipient's display name at send time.")
    sent_at: datetime = Field(description="UTC time on the sender's clock.")
    accepted_at: Optional[datetime] = Field(
        description="When the agent took it into its loop, or the channel delivered it; None while pending."
    )
    message_contents: str = Field(description="Message text.")
    created_at: datetime = Field(description="UTC time the row was inserted.")
    message_index: int = Field(description="Gapless 1-based order within agent_session_id.")
    forced_at: Optional[datetime] = Field(
        description="When the message was forced into the current run; None for normal messages."
    )
    message_type: MessageType = Field(description="What the recipient should do with it.")
    in_reply_to_id: Optional[UUID] = Field(description="Id of the message this one answers.")
    channel_id: Optional[UUID] = Field(description="Channel the message was sent from.")
    cancelled_at: Optional[datetime] = Field(
        description="When it was cancelled before acceptance; None otherwise."
    )
    cancel_reason: Optional[str] = Field(
        description="Why it was cancelled, e.g. 'operator', 'recipient_closed', 'superseded'."
    )
    coalesce_key: Optional[str] = Field(
        description="Key under which a newer pending message replaced this one, if any."
    )

    def is_sender_or_recipient(self, *, participant_id: UUID) -> bool:
        """Return whether ``participant_id`` is this row's sender or recipient.

        Pure membership check only: it says nothing about whether the row may
        still be acted on. Pending state (neither accepted nor cancelled) and
        force's prompt-only rule stay in the repository's guarded SQL updates;
        the gateway's ``by=None`` internal-system cancellation bypass stays in
        the gateway. The predicate therefore returns ``True`` for the sender
        and the recipient of accepted, cancelled and non-prompt rows too.
        The gateway delegates this membership check here so the rule lives on
        the row it governs (one owner, no duplicated literal).

        Args:
            participant_id (UUID): The acting participant.

        Returns:
            bool: ``True`` when the actor is this row's sender or recipient.
        """
        return participant_id in (self.sender_id, self.recipient_id)

    def matches_envelope(self, *, new: NewMessageDAO) -> bool:
        """Return whether this stored row carries exactly the envelope ``new`` would insert.

        Compares the ten sender-supplied fields. ``sent_at`` is compared as a UTC
        instant and ``force`` as ``forced_at is not None``.

        Args:
            new (NewMessageDAO): The envelope a sender wants stored under this row's id.

        Returns:
            bool: ``True`` only when every envelope field is equal.
        """
        return (
            self.id == new.id
            and self.sender_id == new.sender_id
            and self.recipient_id == new.recipient_id
            and self.message_contents == new.message_contents
            and self.message_type == new.message_type
            and self.in_reply_to_id == new.in_reply_to_id
            and self.channel_id == new.channel_id
            and (self.forced_at is not None) == new.force
            and self.coalesce_key == new.coalesce_key
            and self.sent_at == new.sent_at
        )


class SessionSettingsDAO(BaseModel):
    """The settings a session runs its next turn with. Body of a ``configured`` row (113.a.2.5 §4.2)."""

    model_config = ConfigDict(frozen=True)

    model_name: str = Field(min_length=1, description="Canonical model name, e.g. 'claude-opus-5-5'.")
    reasoning_level: ReasoningLevel = Field(description="Active reasoning level after clamping.")

    def to_message_contents(self) -> str:
        """Return this value as the JSON text stored in a ``configured`` row.

        Returns:
            str: JSON object with ``model_name`` and ``reasoning_level``.
        """
        return self.model_dump_json()

    @classmethod
    def from_message(cls, *, message: ChannelMessageDAO) -> "SessionSettingsDAO":
        """Read the settings out of a ``configured`` row.

        Args:
            message (ChannelMessageDAO): The stored settings record.

        Returns:
            SessionSettingsDAO: The settings the record states.
        """
        return cls.model_validate_json(message.message_contents)


class SessionSettingsChangeDAO(BaseModel):
    """What the user asked to change. Body of a ``configure`` row; ``None`` keeps the current value."""

    model_config = ConfigDict(frozen=True)

    model_name: Optional[str] = Field(default=None, min_length=1, description="Model to switch to, if any.")
    reasoning_level: Optional[ReasoningLevel] = Field(
        default=None, description="Reasoning level to switch to, if any."
    )

    @model_validator(mode="after")
    def _require_a_change(self) -> "SessionSettingsChangeDAO":
        """Reject a request that changes nothing, so no empty row is ever written.

        Returns:
            SessionSettingsChangeDAO: This change, unchanged.

        Raises:
            ValueError: Neither ``model_name`` nor ``reasoning_level`` is set.
        """
        if self.model_name is None and self.reasoning_level is None:
            raise ValueError("A settings change must set model_name, reasoning_level or both.")
        return self

    def to_new_message(
        self, *, request_id: UUID, sender_id: UUID, recipient_id: UUID, channel_id: UUID
    ) -> NewMessageDAO:
        """Build the pending ``configure`` row that carries this change.

        Args:
            request_id (UUID): Stable id of the request, so a retry stores one row.
            sender_id (UUID): The desktop user asking.
            recipient_id (UUID): The session's agent participant.
            channel_id (UUID): Channel the request came through.

        Returns:
            NewMessageDAO: Non-forced row coalesced under ``SETTINGS_COALESCE_KEY``.
        """
        return NewMessageDAO(
            id=request_id,
            sender_id=sender_id,
            recipient_id=recipient_id,
            message_contents=self.model_dump_json(exclude_none=True),
            message_type="configure",
            channel_id=channel_id,
            force=False,
            coalesce_key=SETTINGS_COALESCE_KEY,
        )

    @classmethod
    def from_message(cls, *, message: ChannelMessageDAO) -> "SessionSettingsChangeDAO":
        """Read the requested change out of a ``configure`` row.

        Args:
            message (ChannelMessageDAO): The stored settings request.

        Returns:
            SessionSettingsChangeDAO: The change the user asked for.
        """
        return cls.model_validate_json(message.message_contents)
