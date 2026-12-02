"""Remaining specified MIME bounds, charset and recipient decisions."""

from __future__ import annotations

import base64
from email import policy
from email.parser import BytesParser
from typing import Literal

import pytest
from pydantic import ValidationError

from src.connectors.adapters.gmail.dao import GmailSendMessageInputDAO
from src.connectors.adapters.gmail.mime import GmailMimeCodec
from src.connectors.errors import ConnectorTransportError


@pytest.mark.parametrize(
    "charset,content,expected,warning",
    [
        ("iso-8859-1", b"caf\xe9", "café", None),
        ("utf-8", b"a\xff", "a�", "invalid_charset_bytes_replaced"),
        ("unknown-charset", b"a\xff", "a�", "unknown_charset_fallback"),
    ],
)
def test_declared_charset_decoding_is_truthful(
    charset: str, content: bytes, expected: str, warning: str | None
) -> None:
    """Decode known charsets and report replacement/fallback without losing text."""
    decoded = GmailMimeCodec.decode_message_payload(
        raw_message={
            "payload": {
                "mimeType": "text/plain",
                "headers": [{"name": "Content-Type", "value": f"text/plain; charset={charset}"}],
                "body": {"data": base64.urlsafe_b64encode(content).decode("ascii")},
            }
        },
        max_body_chars=256,
    )
    assert decoded.body_text == expected
    assert decoded.warnings == (() if warning is None else (warning,))


@pytest.mark.parametrize("body_format", ["plain", "html"])
@pytest.mark.parametrize("body", ["日本", "日本\r\nline", "日本\n", "日本\rline"])
def test_outbound_body_and_all_headers_match_canonical_input(
    body_format: Literal["plain", "html"], body: str
) -> None:
    """SMTP newline normalization adds no hidden content or recipients."""
    encoded = GmailMimeCodec.build_raw_message(
        sender_email="user@example.com",
        to=("Alice <alice@example.com>",),
        cc=("copy@example.com",),
        bcc=("blind@example.com",),
        subject="日本 topic",
        body=body,
        body_format=body_format,
    )
    message = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(encoded.raw_b64url))
    assert str(message["From"]) == encoded.sender_email
    assert str(message["To"]) == ", ".join(encoded.to)
    assert str(message["Cc"]) == ", ".join(encoded.cc)
    assert str(message["Bcc"]) == ", ".join(encoded.bcc)
    assert str(message["Subject"]) == encoded.subject
    assert str(message["Message-ID"]) == encoded.client_message_id
    canonical: str = body.replace("\r\n", "\n").replace("\r", "\n")
    assert message.get_content().replace("\r\n", "\n") == canonical + (
        "" if canonical.endswith("\n") else "\n"
    )
    assert message.get_content_type() == f"text/{body_format}"


def test_mime_depth_boundary_and_plain_precedence_truncation() -> None:
    """Accept depth 32, reject depth 33, and prefer bounded plain text over HTML."""
    part: dict[str, object] = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/html", "body": {"data": "aHRtbA"}},
            {"mimeType": "text/plain", "body": {"data": "cGxhaW4"}},
        ],
    }
    for _ in range(31):
        part = {"mimeType": "multipart/mixed", "parts": [part]}
    decoded = GmailMimeCodec.decode_message_payload(raw_message={"payload": part}, max_body_chars=3)
    assert decoded.body_text == "pla"
    assert decoded.body_truncated is True
    assert decoded.body_mime_type == "text/plain"
    with pytest.raises(ConnectorTransportError, match="malformed_mime_structure"):
        GmailMimeCodec.decode_message_payload(
            raw_message={"payload": {"mimeType": "multipart/mixed", "parts": [part]}}, max_body_chars=3
        )


def test_recipient_total_cap_and_controls_are_enforced() -> None:
    """Cross-list dedup precedes the total cap; header controls never reach MIME."""
    recipients: tuple[str, ...] = tuple(f"user{index}@example.com" for index in range(101))
    with pytest.raises(ValidationError):
        GmailSendMessageInputDAO(
            to=recipients[:50], cc=recipients[50:100], bcc=recipients[100:], subject="s", body="b"
        )
    accepted = GmailSendMessageInputDAO(
        to=recipients[:50], cc=recipients[50:100], bcc=(recipients[0],), subject="s", body="b"
    )
    assert accepted.bcc == ()
    for control in ("\x00", "\x01", "\x7f", "\r", "\n"):
        with pytest.raises(ValidationError):
            GmailSendMessageInputDAO(to=("user@example.com",), subject=f"subject{control}", body="body")
