"""Pure RFC message encoding, fail-closed reply headers and bounded MIME decoding."""

from __future__ import annotations

import base64
import codecs
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from email import policy
from email.headerregistry import AddressHeader, HeaderRegistry
from email.message import EmailMessage, Message
from email.utils import format_datetime, make_msgid
from uuid import uuid4
from typing import Literal, Optional

from pydantic import ValidationError

from src.connectors.adapters.gmail.dao import (
    MAX_GMAIL_MIME_DEPTH,
    ComputedReplyHeadersDAO,
    DecodedGmailMessageDAO,
    EncodedGmailMessageDAO,
    GmailAttachmentMetadataDAO,
    GmailCreateDraftInputDAO,
    GmailThreadHeaderMessageDAO,
    mailbox_key,
    reject_header_controls,
    validate_and_normalize_mailboxes,
    validate_message_id,
)
from src.connectors.adapters.google_auth import validate_strict_addr_spec
from src.connectors.errors import ConnectorConfigError, ConnectorTransportError


class GmailMimeCodec:
    """Own Gmail MIME bytes and reply rules without network or persistence effects."""

    @classmethod
    def build_raw_message(
        cls,
        *,
        sender_email: str,
        to: tuple[str, ...],
        subject: str,
        body: str,
        body_format: Literal["plain", "html"],
        cc: tuple[str, ...] = (),
        bcc: tuple[str, ...] = (),
        in_reply_to: Optional[str] = None,
        references: tuple[str, ...] = (),
        now_utc: Optional[datetime] = None,
        message_id_domain: Optional[str] = None,
    ) -> EncodedGmailMessageDAO:
        """Encode authenticated sender and validated recipients once, including Bcc.

        Called during preparation; the resulting bytes must not be rebuilt at dispatch.

        Args:
            sender_email (str): Verified Google account address, never a caller alias.
            to (tuple[str, ...]): Primary recipient mailboxes.
            subject (str): Control-free subject.
            body (str): Full body; CRLF and CR normalize to LF before SMTP encoding.
            body_format (Literal["plain", "html"]): MIME text subtype.
            cc (tuple[str, ...]): Copied recipients. Defaults to ().
            bcc (tuple[str, ...]): Hidden recipients, serialized for Gmail delivery. Defaults to ().
            in_reply_to (Optional[str]): Valid RFC target Message-ID. Defaults to None.
            references (tuple[str, ...]): Ordered RFC threading tokens. Defaults to ().
            now_utc (Optional[datetime]): Date override. Defaults to current UTC time.
            message_id_domain (Optional[str]): Message-ID domain override. Defaults to sender domain.

        Returns:
            EncodedGmailMessageDAO: Frozen wire bytes and normalized preview headers.

        Raises:
            ValueError: Sender or threading headers are invalid.
            ValidationError: Message fields violate recipient or header bounds.
        """
        sender_email = validate_strict_addr_spec(sender_email)
        outbound: GmailCreateDraftInputDAO = GmailCreateDraftInputDAO(
            to=to, cc=cc, bcc=bcc, subject=subject, body=body, body_format=body_format
        )
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = sender_email
        message["To"] = ", ".join(outbound.to)
        if outbound.cc:
            message["Cc"] = ", ".join(outbound.cc)
        if outbound.bcc:
            message["Bcc"] = ", ".join(outbound.bcc)
        message["Subject"] = outbound.subject
        message["Date"] = format_datetime(
            (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc), usegmt=True
        )
        client_message_id: str = validate_message_id(
            make_msgid(idstring=f"slo-{uuid4().hex}", domain=message_id_domain or sender_email.split("@")[1])
        )
        message["Message-ID"] = client_message_id
        if in_reply_to is not None:
            message["In-Reply-To"] = validate_message_id(in_reply_to)
        if references:
            message["References"] = " ".join(validate_message_id(value) for value in references)
        message.set_content(
            body.replace("\r\n", "\n").replace("\r", "\n"), subtype=body_format, charset="utf-8"
        )
        return EncodedGmailMessageDAO(
            raw_b64url=base64.urlsafe_b64encode(message.as_bytes()).decode("ascii"),
            client_message_id=client_message_id,
            sender_email=sender_email,
            to=outbound.to,
            cc=outbound.cc,
            bcc=outbound.bcc,
            subject=outbound.subject,
        )

    @classmethod
    def build_reply_headers(
        cls,
        *,
        target: GmailThreadHeaderMessageDAO,
        authenticated_email: str,
        reply_all: bool,
        extra_cc: tuple[str, ...],
        extra_bcc: tuple[str, ...],
    ) -> ComputedReplyHeadersDAO:
        """Resolve non-self recipients and mandatory threading headers before any write.

        Args:
            target (GmailThreadHeaderMessageDAO): Selected message metadata in conversation order.
            authenticated_email (str): Verified sender excluded from derived recipients.
            reply_all (bool): Include the target's remaining To and Cc recipients.
            extra_cc (tuple[str, ...]): Caller-requested copied recipients.
            extra_bcc (tuple[str, ...]): Caller-requested hidden recipients.

        Returns:
            ComputedReplyHeadersDAO: Validated, deduplicated recipients and threading headers.

        Raises:
            ConnectorConfigError: The target cannot safely receive an RFC-threaded reply.
        """
        try:
            in_reply_to: str = validate_message_id(target.rfc822_message_id or "")
        except ValueError:
            raise ConnectorConfigError("missing_or_invalid_target_message_id") from None
        if not target.subject or not target.subject.strip():
            raise ConnectorConfigError("missing_target_subject")
        try:
            subject: str = reject_header_controls(target.subject).strip()
            references_text: str = reject_header_controls(target.references or "")
            references: list[str] = list(dict.fromkeys(re.findall(r"<[^<>]+>", references_text)))
            references = [validate_message_id(value) for value in references if value != in_reply_to]
            references.append(in_reply_to)
            to: tuple[str, ...] = cls._non_self_mailboxes(
                value=target.reply_to, authenticated_email=authenticated_email
            )
            to = to or cls._non_self_mailboxes(value=target.sender, authenticated_email=authenticated_email)
            to = to or cls._non_self_mailboxes(value=target.to, authenticated_email=authenticated_email)
            if not to:
                raise ConnectorConfigError("no_external_reply_recipient")
            copied: tuple[str, ...] = ()
            if reply_all:
                copied = cls._non_self_mailboxes(
                    value=target.to, authenticated_email=authenticated_email
                ) + cls._non_self_mailboxes(value=target.cc, authenticated_email=authenticated_email)
            return ComputedReplyHeadersDAO(
                to=to,
                cc=validate_and_normalize_mailboxes(addresses=(*copied, *extra_cc)),
                bcc=extra_bcc,
                subject=subject if subject.lower().startswith("re:") else f"Re: {subject}",
                in_reply_to=in_reply_to,
                references=tuple(references),
            )
        except (ValueError, ValidationError):
            raise ConnectorConfigError("invalid_reply_headers") from None

    @staticmethod
    def _non_self_mailboxes(*, value: Optional[str], authenticated_email: str) -> tuple[str, ...]:
        """Parse an RFC header list, reject defects and remove the authenticated mailbox."""
        if not value:
            return ()
        reject_header_controls(value)
        header = HeaderRegistry()("To", value)
        if (
            not isinstance(header, AddressHeader)
            or header.defects
            or any(group.display_name is not None for group in header.groups)
        ):
            raise ValueError("Invalid reply mailbox header")
        mailboxes: tuple[str, ...] = validate_and_normalize_mailboxes(
            addresses=tuple(str(address) for address in header.addresses)
        )
        return tuple(mailbox for mailbox in mailboxes if mailbox_key(mailbox) != authenticated_email.lower())

    @classmethod
    def decode_message_payload(
        cls, *, raw_message: Mapping[str, object], max_body_chars: int
    ) -> DecodedGmailMessageDAO:
        """Select inline plain text before HTML, excluding attachments and bounding recursion.

        Args:
            raw_message (Mapping[str, object]): Untrusted Gmail full-message object.
            max_body_chars (int): Maximum characters returned from the selected body.

        Returns:
            DecodedGmailMessageDAO: Body, truncation/unavailability facts and attachment metadata.

        Raises:
            ConnectorTransportError: Provider MIME structure exceeds bounds or is malformed.
        """
        payload: object = raw_message.get("payload", {})
        candidates: list[tuple[str, str]] = []
        attachments: list[GmailAttachmentMetadataDAO] = []
        warnings: list[str] = []
        cls._collect_parts(
            part=payload, depth=0, candidates=candidates, attachments=attachments, warnings=warnings
        )
        selected: Optional[tuple[str, str]] = next(
            (item for item in candidates if item[0] == "text/plain"), None
        )
        selected = selected or next(iter(candidates), None)
        if selected is not None:
            mime_type, text = selected
            return DecodedGmailMessageDAO(
                body_text=text[:max_body_chars],
                body_mime_type=mime_type,
                body_truncated=len(text) > max_body_chars,
                attachments=tuple(attachments),
                warnings=tuple(dict.fromkeys(warnings)),
            )
        reason: Literal["externalized_body_attachment", "undecodable_body", "no_text_body"] = "no_text_body"
        if "externalized_body_attachment" in warnings:
            reason = "externalized_body_attachment"
        elif "undecodable_body" in warnings:
            reason = "undecodable_body"
        return DecodedGmailMessageDAO(
            body_unavailable_reason=reason,
            attachments=tuple(attachments),
            warnings=tuple(dict.fromkeys(warnings)),
        )

    @classmethod
    def _collect_parts(
        cls,
        *,
        part: object,
        depth: int,
        candidates: list[tuple[str, str]],
        attachments: list[GmailAttachmentMetadataDAO],
        warnings: list[str],
    ) -> None:
        """Traverse one bounded MIME subtree and collect body candidates without attachment content."""
        if depth > MAX_GMAIL_MIME_DEPTH or not isinstance(part, dict):
            raise ConnectorTransportError("malformed_mime_structure")
        mime_type: object = part.get("mimeType", "application/octet-stream")
        body: object = part.get("body", {})
        if not isinstance(body, dict) or not isinstance(mime_type, str):
            raise ConnectorTransportError("malformed_mime_structure")
        headers: dict[str, str] = cls.read_headers(payload=part)
        filename: object = part.get("filename", "")
        is_attachment: bool = bool(filename) or headers.get("content-disposition", "").lower().startswith(
            "attachment"
        )
        externalized: bool = bool(body.get("attachmentId")) and not body.get("data")
        if is_attachment or externalized:
            try:
                attachments.append(
                    GmailAttachmentMetadataDAO.model_validate(
                        {
                            "filename": filename,
                            "mime_type": mime_type,
                            "size_bytes": body.get("size", 0),
                            "attachment_id": body.get("attachmentId"),
                        }
                    )
                )
            except ValidationError:
                raise ConnectorTransportError("malformed_mime_structure") from None
        if is_attachment:
            return
        if mime_type in {"text/plain", "text/html"}:
            cls._collect_text(
                body=body, mime_type=mime_type, headers=headers, candidates=candidates, warnings=warnings
            )
        parts: object = part.get("parts", [])
        if not isinstance(parts, list):
            raise ConnectorTransportError("malformed_mime_structure")
        for child in parts:
            cls._collect_parts(
                part=child, depth=depth + 1, candidates=candidates, attachments=attachments, warnings=warnings
            )

    @staticmethod
    def read_headers(*, payload: Mapping[str, object]) -> dict[str, str]:
        """Validate provider header structure while retaining first-seen header values.

        Args:
            payload (Mapping[str, object]): Gmail MIME part containing a header list.

        Returns:
            dict[str, str]: Lowercase header names mapped to their first values.

        Raises:
            ConnectorTransportError: Header containers, names or values are malformed.
        """
        raw_headers: object = payload.get("headers", [])
        if not isinstance(raw_headers, list):
            raise ConnectorTransportError("malformed_provider_response")
        headers: dict[str, str] = {}
        for header in raw_headers:
            if (
                not isinstance(header, dict)
                or not isinstance(header.get("name"), str)
                or not isinstance(header.get("value"), str)
            ):
                raise ConnectorTransportError("malformed_provider_response")
            headers.setdefault(header["name"].lower(), header["value"])
        return headers

    @staticmethod
    def _collect_text(
        *,
        body: Mapping[str, object],
        mime_type: str,
        headers: dict[str, str],
        candidates: list[tuple[str, str]],
        warnings: list[str],
    ) -> None:
        """Strictly decode one inline text candidate with deterministic charset warnings."""
        encoded: object = body.get("data")
        if encoded is None and body.get("attachmentId"):
            warnings.append("externalized_body_attachment")
            return
        if encoded is None:
            return
        if (
            not isinstance(encoded, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", encoded)
            or len(encoded.rstrip("=")) % 4 == 1
        ):
            warnings.append("undecodable_body")
            return
        unpadded: str = encoded.rstrip("=")
        decoded: bytes = base64.urlsafe_b64decode(unpadded + "=" * (-len(unpadded) % 4))
        content_type = Message()
        content_type["Content-Type"] = headers.get("content-type", mime_type)
        charset: str = content_type.get_content_charset() or "utf-8"
        try:
            codecs.lookup(charset)
        except LookupError:
            warnings.append("unknown_charset_fallback")
            candidates.append((mime_type, decoded.decode("utf-8", errors="replace")))
            return
        try:
            text: str = decoded.decode(charset)
        except UnicodeDecodeError:
            text = decoded.decode(charset, errors="replace")
            warnings.append("invalid_charset_bytes_replaced")
        candidates.append((mime_type, text))
