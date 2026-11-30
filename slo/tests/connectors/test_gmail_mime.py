"""Gmail MIME security and canonical message behavior."""

from __future__ import annotations

import base64
from email import policy
from email.parser import BytesParser

import pytest
from pydantic import ValidationError


def test_gmail_mime_codec_and_dao_security_and_decoding_guards() -> None:
    """Reject header/address injection and serialize every recipient and canonical Unicode body."""
    from src.connectors.adapters.gmail.dao import GmailSendMessageInputDAO
    from src.connectors.adapters.gmail.mime import GmailMimeCodec

    for address in (
        "a@example.com,b@example.com",
        "group: a@example.com;",
        "a@example.com\r\nBcc: b@example.com",
        "a@@b",
    ):
        with pytest.raises(ValidationError):
            GmailSendMessageInputDAO(to=(address,), subject="Hello", body="Hi")
    outbound = GmailSendMessageInputDAO(
        to=("a@example.com",),
        cc=("A@example.com", "b@example.com"),
        bcc=("b@example.com", "c@example.com"),
        subject="Hello 日本",
        body="Hello\r\n日本",
    )
    assert outbound.cc == ("b@example.com",)
    assert outbound.bcc == ("c@example.com",)
    encoded = GmailMimeCodec.build_raw_message(sender_email="user@example.com", **outbound.model_dump())
    message = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(encoded.raw_b64url))
    assert str(message["From"]) == "user@example.com"
    assert str(message["Bcc"]) == "c@example.com"
    assert str(message["Subject"]) == "Hello 日本"
    assert str(message["Message-ID"]) == encoded.client_message_id
    assert message["Date"]
    assert message.get_content().replace("\r\n", "\n") == "Hello\n日本\n"


@pytest.mark.parametrize("data,reason", [("!!!!", "undecodable_body"), (None, "no_text_body")])
def test_mime_reports_unavailable_body(data: str | None, reason: str) -> None:
    """Do not silently accept corrupt base64 as an empty successful body."""
    from src.connectors.adapters.gmail.mime import GmailMimeCodec

    decoded = GmailMimeCodec.decode_message_payload(
        raw_message={"payload": {"mimeType": "text/plain", "body": {"data": data}}},
        max_body_chars=256,
    )
    assert decoded.body_unavailable_reason == reason


def test_mime_prefers_inline_html_over_externalized_plain_and_excludes_attachments() -> None:
    """Select decodable inline text before externalized text and never select attachments."""
    from src.connectors.adapters.gmail.mime import GmailMimeCodec

    decoded = GmailMimeCodec.decode_message_payload(
        raw_message={
            "payload": {
                "mimeType": "multipart/mixed",
                "parts": [
                    {
                        "mimeType": "text/plain",
                        "filename": "secret.txt",
                        "body": {"data": "c2VjcmV0", "size": 6},
                    },
                    {"mimeType": "text/plain", "body": {"attachmentId": "attachment", "size": 10}},
                    {"mimeType": "text/html", "body": {"data": "PGI-aGk8L2I-"}},
                ],
            }
        },
        max_body_chars=256,
    )
    assert decoded.body_text == "<b>hi</b>"
    assert decoded.body_mime_type == "text/html"
    assert len(decoded.attachments) == 2


def test_reply_headers_self_sent_and_fail_closed_guards() -> None:
    """Reply to external recipients of self-sent mail and require real threading headers."""
    from src.connectors.adapters.gmail.dao import GmailThreadHeaderMessageDAO
    from src.connectors.adapters.gmail.mime import GmailMimeCodec
    from src.connectors.errors import ConnectorConfigError

    target = GmailThreadHeaderMessageDAO(
        message_id="message",
        thread_id="thread",
        sender="user@example.com",
        to="other@example.com",
        subject="Topic",
        rfc822_message_id="<target@example.com>",
    )
    headers = GmailMimeCodec.build_reply_headers(
        target=target, authenticated_email="user@example.com", reply_all=False, extra_cc=(), extra_bcc=()
    )
    assert headers.to == ("other@example.com",)
    assert headers.subject == "Re: Topic"
    assert headers.references == ("<target@example.com>",)
    for changes in ({"subject": " "}, {"rfc822_message_id": None}, {"to": "user@example.com"}):
        with pytest.raises(ConnectorConfigError):
            GmailMimeCodec.build_reply_headers(
                target=target.model_copy(update=changes),
                authenticated_email="user@example.com",
                reply_all=False,
                extra_cc=(),
                extra_bcc=(),
            )
