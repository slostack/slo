"""Frozen Gmail action, message and MIME data with strict header and recipient guards."""

from __future__ import annotations

import re
from collections.abc import Sequence
from email.headerregistry import AddressHeader, HeaderRegistry
from email.utils import parseaddr
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, AfterValidator, field_validator, model_validator

from src.connectors.adapters.google_auth import validate_strict_addr_spec

GMAIL_SCOPE_READONLY: str = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SCOPE_COMPOSE: str = "https://www.googleapis.com/auth/gmail.compose"
GMAIL_SCOPE_SEND: str = "https://www.googleapis.com/auth/gmail.send"
MAX_GMAIL_RECIPIENTS_TOTAL: int = 100
MAX_GMAIL_RESPONSE_BYTES: int = 10 * 1024 * 1024
MAX_GMAIL_THREAD_MESSAGES: int = 100
MAX_GMAIL_THREAD_METADATA_MESSAGES: int = 500
MAX_GMAIL_MIME_DEPTH: int = 32
_GMAIL_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_HEADER_REGISTRY: HeaderRegistry = HeaderRegistry()
BodyUnavailableReason = Literal["externalized_body_attachment", "no_text_body", "undecodable_body"]


def validate_gmail_id(value: str) -> str:
    """Reject hostile provider IDs before URL construction or publication.

    Args:
        value (str): Provider identifier, from caller input or an HTTP response.

    Returns:
        str: The unchanged URL-safe identifier.

    Raises:
        ValueError: The identifier violates the 1–128 character allowlist.
    """
    if not _GMAIL_ID_RE.fullmatch(value):
        raise ValueError("Invalid Gmail ID")
    return value


def reject_header_controls(value: str) -> str:
    """Reject header controls before trimming or parsing untrusted input.

    Args:
        value (str): Untrusted header or search input.

    Returns:
        str: Unchanged control-free text.

    Raises:
        ValueError: ASCII controls or DEL are present.
    """
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("Header controls are forbidden")
    return value


def validate_message_id(value: str) -> str:
    """Require a single RFC message-id suitable for threading headers.

    Args:
        value (str): One angle-bracketed RFC Message-ID token.

    Returns:
        str: Unchanged validated token.

    Raises:
        ValueError: Controls, whitespace or malformed token structure are present.
    """
    reject_header_controls(value)
    if not re.fullmatch(r"<[^\s<>@]+@[^\s<>@]+>", value):
        raise ValueError("Invalid RFC message-id")
    return value


def validate_and_normalize_mailboxes(*, addresses: Sequence[str], max_count: int = 50) -> tuple[str, ...]:
    """Accept one mailbox per item, rejecting groups and deduplicating by addr-spec.

    Args:
        addresses (Sequence[str]): Mailbox strings, optionally containing display names.
        max_count (int): Maximum input items before deduplication. Defaults to 50.

    Returns:
        tuple[str, ...]: Normalized mailboxes in first-seen order.

    Raises:
        ValueError: Count exceeded, header controls, group syntax or malformed addresses.
    """
    if len(addresses) > max_count:
        raise ValueError("Too many recipients")
    normalized: list[str] = []
    seen: set[str] = set()
    for value in addresses:
        reject_header_controls(value)
        header = _HEADER_REGISTRY("To", value.strip())
        if not isinstance(header, AddressHeader) or header.defects or len(header.groups) != 1:
            raise ValueError("Expected one valid mailbox")
        group = header.groups[0]
        if group.display_name is not None or len(group.addresses) != 1:
            raise ValueError("Groups and multiple mailboxes are forbidden")
        mailbox = group.addresses[0]
        address: str = validate_strict_addr_spec(mailbox.addr_spec)
        if address.lower() not in seen:
            normalized.append(str(mailbox))
            seen.add(address.lower())
    return tuple(normalized)


def mailbox_key(value: str) -> str:
    """Return the case-insensitive address of an already validated mailbox."""
    return parseaddr(value)[1].lower()


GmailID = Annotated[str, AfterValidator(validate_gmail_id)]
HeaderText = Annotated[str, AfterValidator(reject_header_controls)]
MessageID = Annotated[str, AfterValidator(validate_message_id)]


class GmailDAO(BaseModel):
    """Reject unknown fields and prevent reassignment of validated Gmail data."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class GmailSearchMessagesInputDAO(GmailDAO):
    """Bound one Gmail search page."""

    query: HeaderText = Field(min_length=1, max_length=1000, description="Gmail search query.")
    max_results: int = Field(default=10, ge=1, le=50, description="Maximum metadata results.")
    page_token: Optional[HeaderText] = Field(
        default=None, max_length=512, description="Opaque next-page token."
    )
    include_spam_trash: bool = Field(default=False, description="Include spam and trash.")


class GmailGetMessageInputDAO(GmailDAO):
    """Select a bounded message body."""

    message_id: GmailID = Field(description="Gmail message ID.")
    max_body_chars: int = Field(default=16000, ge=256, le=64000, description="Decoded body character cap.")


class GmailGetThreadInputDAO(GmailDAO):
    """Select a bounded conversation."""

    thread_id: GmailID = Field(description="Gmail thread ID.")
    max_body_chars_per_message: int = Field(
        default=8000, ge=256, le=32000, description="Per-message body cap."
    )


class GmailRecipientsDAO(GmailDAO):
    """Own recipient normalization, cross-list precedence and the total recipient cap."""

    to: tuple[str, ...] = Field(min_length=1, max_length=50, description="Primary recipients.")
    cc: tuple[str, ...] = Field(default=(), max_length=50, description="Visible copied recipients.")
    bcc: tuple[str, ...] = Field(default=(), max_length=50, description="Blind copied recipients.")
    subject: HeaderText = Field(min_length=1, max_length=998, description="Control-free subject.")

    @field_validator("to", "cc", "bcc")
    @classmethod
    def _normalize_recipients(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Validate every single mailbox before cross-list deduplication."""
        return validate_and_normalize_mailboxes(addresses=value)

    @field_validator("subject")
    @classmethod
    def _require_subject(cls, value: str) -> str:
        """Reject blank subjects and normalize outer whitespace."""
        if not value.strip():
            raise ValueError("Subject must not be blank")
        return value.strip()

    @model_validator(mode="after")
    def _deduplicate_recipients(self) -> GmailRecipientsDAO:
        """Apply To, Cc, Bcc precedence while preserving each first-seen mailbox."""
        seen: set[str] = set()
        for field_name in ("to", "cc", "bcc"):
            kept: list[str] = []
            for mailbox in getattr(self, field_name):
                if mailbox_key(mailbox) not in seen:
                    seen.add(mailbox_key(mailbox))
                    kept.append(mailbox)
            object.__setattr__(self, field_name, tuple(kept))
        if len(seen) > MAX_GMAIL_RECIPIENTS_TOTAL:
            raise ValueError("Too many total recipients")
        return self


class GmailCreateDraftInputDAO(GmailRecipientsDAO):
    """Standalone draft, including an intentionally empty body."""

    body: str = Field(max_length=200000, description="Full draft body.")
    body_format: Literal["plain", "html"] = Field(default="plain", description="MIME text subtype.")


class GmailSendMessageInputDAO(GmailCreateDraftInputDAO):
    """Standalone send requiring a nonempty body."""

    body: str = Field(min_length=1, max_length=200000, description="Full message body.")


class GmailReplyToThreadInputDAO(GmailDAO):
    """Reply selection and additional recipients; resolved recipients come from thread metadata."""

    thread_id: GmailID = Field(description="Thread receiving the reply.")
    body: str = Field(min_length=1, max_length=200000, description="Full reply body.")
    reply_to_message_id: Optional[GmailID] = Field(
        default=None, description="Target message, latest when absent."
    )
    reply_all: bool = Field(default=False, description="Include non-self thread recipients.")
    cc: tuple[str, ...] = Field(default=(), max_length=50, description="Additional copied recipients.")
    bcc: tuple[str, ...] = Field(default=(), max_length=50, description="Additional blind recipients.")
    body_format: Literal["plain", "html"] = Field(default="plain", description="MIME text subtype.")

    @field_validator("cc", "bcc")
    @classmethod
    def _normalize_recipients(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Reject multiple addresses within one recipient item."""
        return validate_and_normalize_mailboxes(addresses=value)


class GmailProfileDAO(GmailDAO):
    """Mailbox metadata, never a substitute for OIDC identity."""

    email_address: str = Field(min_length=3, description="Mailbox address.")
    messages_total: Optional[int] = Field(default=None, ge=0, description="Mailbox message count.")
    threads_total: Optional[int] = Field(default=None, ge=0, description="Mailbox conversation count.")
    history_id: Optional[str] = Field(default=None, description="Mailbox history cursor.")


class GmailAttachmentMetadataDAO(GmailDAO):
    """Attachment metadata without downloading bytes."""

    filename: str = Field(description="Provider filename, never a local path.")
    mime_type: str = Field(description="Part MIME type.")
    size_bytes: int = Field(ge=0, description="Reported attachment byte count.")
    attachment_id: Optional[str] = Field(default=None, description="Opaque attachment reference.")


class DecodedGmailMessageDAO(GmailDAO):
    """Selected inline text with truthful attachment and decoding diagnostics."""

    body_text: str = Field(default="", description="Selected bounded text.")
    body_mime_type: str = Field(default="text/plain", description="Selected text MIME type.")
    body_truncated: bool = Field(default=False, description="Whether selected text exceeded the cap.")
    body_unavailable_reason: Optional[BodyUnavailableReason] = Field(
        default=None, description="Reason no inline body is available."
    )
    attachments: tuple[GmailAttachmentMetadataDAO, ...] = Field(
        default=(), description="Attachment metadata only."
    )
    warnings: tuple[str, ...] = Field(default=(), description="Safe decode warning codes.")


class GmailThreadHeaderMessageDAO(GmailDAO):
    """Validated message identity and untrusted RFC header values."""

    message_id: GmailID = Field(description="Gmail message ID.")
    thread_id: GmailID = Field(description="Gmail thread ID.")
    rfc822_message_id: Optional[str] = Field(default=None, description="RFC Message-ID header.")
    references: Optional[str] = Field(default=None, description="RFC References header.")
    sender: Optional[str] = Field(default=None, description="From header.")
    to: Optional[str] = Field(default=None, description="To header.")
    cc: Optional[str] = Field(default=None, description="Cc header.")
    reply_to: Optional[str] = Field(default=None, description="Reply-To header.")
    subject: Optional[str] = Field(default=None, description="Subject header.")


class GmailMessageDetailDAO(GmailThreadHeaderMessageDAO, DecodedGmailMessageDAO):
    """Message headers, bounded body and attachment metadata."""

    date: Optional[str] = Field(default=None, description="Date header.")
    label_ids: tuple[str, ...] = Field(default=(), description="Provider labels.")
    snippet: str = Field(default="", description="Provider preview text.")


class GmailMessageSummaryDAO(GmailDAO):
    """Search-result metadata without body retrieval."""

    message_id: GmailID = Field(description="Gmail message ID.")
    thread_id: GmailID = Field(description="Gmail thread ID.")
    sender: Optional[str] = Field(default=None, description="From header.")
    recipients: Optional[str] = Field(default=None, description="To header.")
    subject: Optional[str] = Field(default=None, description="Subject header.")
    date: Optional[str] = Field(default=None, description="Date header.")
    snippet: str = Field(default="", description="Provider preview text.")
    label_ids: tuple[str, ...] = Field(default=(), description="Provider labels.")


class GmailSearchResultDAO(GmailDAO):
    """One bounded search page."""

    messages: tuple[GmailMessageSummaryDAO, ...] = Field(default=(), description="Metadata results.")
    next_page_token: Optional[str] = Field(default=None, description="Next-page cursor.")
    result_size_estimate: int = Field(default=0, ge=0, description="Estimated matching count.")


class GmailThreadMetadataDAO(GmailDAO):
    """Bounded conversation metadata for reply preparation."""

    thread_id: GmailID = Field(description="Conversation ID.")
    messages: tuple[GmailThreadHeaderMessageDAO, ...] = Field(
        default=(), max_length=500, description="Messages in conversation order."
    )


class GmailThreadDetailDAO(GmailDAO):
    """Conversation detail with explicit truncation information."""

    thread_id: GmailID = Field(description="Conversation ID.")
    history_id: Optional[str] = Field(default=None, description="Conversation history cursor.")
    message_count: int = Field(ge=0, le=100, description="Returned message count.")
    total_messages_in_thread: int = Field(ge=0, description="Provider message count before truncation.")
    messages_truncated: bool = Field(default=False, description="Whether message count exceeded 100.")
    messages: tuple[GmailMessageDetailDAO, ...] = Field(default=(), description="Bounded decoded messages.")


class GmailWireDraftResponseDAO(GmailDAO):
    """Validated draft creation acknowledgement."""

    draft_id: GmailID = Field(description="Created draft ID.")
    message_id: GmailID = Field(description="Draft message ID.")
    thread_id: Optional[GmailID] = Field(default=None, description="Draft thread ID when supplied.")


class GmailWireSendResponseDAO(GmailDAO):
    """Validated send acknowledgement."""

    message_id: GmailID = Field(description="Sent message ID.")
    thread_id: GmailID = Field(description="Sent conversation ID.")
    label_ids: tuple[str, ...] = Field(default=(), description="Provider labels.")


class GmailDraftResultDAO(GmailWireDraftResponseDAO):
    """Draft acknowledgement correlated to the frozen local Message-ID."""

    client_message_id: MessageID = Field(description="RFC Message-ID for reconciliation.")


class GmailSendResultDAO(GmailWireSendResponseDAO):
    """Send acknowledgement correlated to the frozen local Message-ID."""

    client_message_id: MessageID = Field(description="RFC Message-ID for reconciliation.")


class ComputedReplyHeadersDAO(GmailRecipientsDAO):
    """Resolved and validated reply recipients and threading headers."""

    in_reply_to: MessageID = Field(description="Target RFC Message-ID.")
    references: tuple[MessageID, ...] = Field(min_length=1, description="Ordered RFC References.")


class EncodedGmailMessageDAO(GmailRecipientsDAO):
    """Frozen RFC MIME bytes and the exact displayed headers."""

    raw_b64url: str = Field(min_length=1, description="Base64url encoded RFC message.")
    client_message_id: MessageID = Field(description="Generated RFC Message-ID.")
    sender_email: Annotated[str, AfterValidator(validate_strict_addr_spec)] = Field(
        description="Authenticated sender address."
    )
