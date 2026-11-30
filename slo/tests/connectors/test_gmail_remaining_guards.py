"""Offline adapter admission and MIME construction safety cases."""

from __future__ import annotations

import base64
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import ValidationError

from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from src.connectors.adapters.gmail.client import GmailAPIClient
from src.connectors.adapters.gmail.dao import ComputedReplyHeadersDAO, EncodedGmailMessageDAO
from src.connectors.adapters.gmail.mime import GmailMimeCodec
from src.connectors.adapters.google_auth import GoogleAuthClientConfigDAO, GoogleAuthHelper
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorTransportError,
    ConnectorStaleAuthorizationError,
)
from tests.connectors.test_gmail_journey import finalize_prepared
from tests.connectors.test_google_auth import build_google_context


@pytest.mark.parametrize("empty", [True, False])
async def test_reply_target_failure_never_posts(*, empty: bool) -> None:
    """Reject empty conversations and absent explicit targets after one metadata GET."""
    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Record all requests, including forbidden sends."""
        calls.append(request.method)
        return web.json_response(
            {"id": "thread", "messages": [] if empty else [{"id": "message", "threadId": "thread"}]}
        )

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", google)
    async with TestServer(application) as server:
        adapter = GmailConnectorAdapter(base_url=str(server.make_url("/")))
        try:
            with pytest.raises(
                ConnectorTransportError if empty else ConnectorConfigError,
                match="empty_thread" if empty else "message_not_in_thread",
            ):
                await adapter.prepare_action(
                    context=build_google_context(),
                    action_id="gmail_reply_to_thread",
                    arguments={"thread_id": "thread", "reply_to_message_id": "absent", "body": "Reply"},
                )
            assert calls == ["GET"]
        finally:
            await adapter.close()


@pytest.mark.parametrize("fault", ["conflict", "connector", "action", "digest", "operation"])
async def test_prepared_dispatch_rejects_conflicts_without_http(*, fault: str) -> None:
    """Fail before the transport for inconsistent or altered frozen dispatch input."""
    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Count any forbidden transport request."""
        calls.append(request.method)
        return web.json_response({"id": "sent", "threadId": "thread"})

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", google)
    async with TestServer(application) as server:
        adapter = GmailConnectorAdapter(base_url=str(server.make_url("/")))
        context = build_google_context()
        try:
            prepared = await adapter.prepare_action(
                context=context,
                action_id="gmail_send_message",
                arguments={"to": ["other@example.com"], "subject": "Topic", "body": "Body"},
            )
            if fault == "operation":
                prepared = prepared.model_copy(update={"wire_plan_json": '{"operation":"create_draft"}'})
            frozen = finalize_prepared(prepared)
            updates: dict[str, str] = {
                "connector": {"connector_id": "other"},
                "action": {"action_id": "gmail_create_draft"},
                "digest": {"payload_sha256": "0" * 64},
            }.get(fault, {})
            frozen = frozen.model_copy(update=updates)
            with pytest.raises(
                ConnectorStaleAuthorizationError if fault == "digest" else ConnectorConfigError
            ):
                await adapter.execute(
                    context=context,
                    action_id="gmail_send_message",
                    prepared_action=frozen,
                    arguments={} if fault == "conflict" else None,
                )
            assert calls == []
        finally:
            await adapter.close()


async def test_borrowed_gmail_http_remains_usable_after_adapter_close() -> None:
    """Adapter teardown does not retire a caller-owned HTTP connection pool."""

    async def google(request: web.Request) -> web.Response:
        """Return a local profile to demonstrate continued client usability."""
        return web.json_response({"emailAddress": "user@example.com"})

    application = web.Application()
    application.router.add_get("/gmail/v1/users/me/profile", google)
    async with TestServer(application) as server, httpx.AsyncClient() as http_client:
        client = GmailAPIClient(base_url=str(server.make_url("/")), http_client=http_client)
        adapter = GmailConnectorAdapter(client=client, http_client=http_client)
        await adapter.close()
        await adapter.close()
        assert (await client.get_profile(access_token="synthetic")).email_address == "user@example.com"
        await client.close()
        assert not http_client.is_closed
        assert (await http_client.get(str(server.make_url("/gmail/v1/users/me/profile")))).status_code == 200


@pytest.mark.parametrize("model", [ComputedReplyHeadersDAO, EncodedGmailMessageDAO])
@pytest.mark.parametrize(
    "field,value",
    [
        ("to", ("group: a@example.com;",)),
        ("subject", "bad\r\nSubject: injected"),
        ("bcc", ("a@example.com,b@example.com",)),
    ],
)
def test_direct_mime_dao_rejects_header_smuggling(
    *, model: type[ComputedReplyHeadersDAO] | type[EncodedGmailMessageDAO], field: str, value: object
) -> None:
    """Direct construction cannot bypass inherited mailbox and header guards."""
    values: dict[str, object] = {"to": ("a@example.com",), "subject": "Topic"}
    if model is ComputedReplyHeadersDAO:
        values.update(in_reply_to="<target@example.com>", references=("<target@example.com>",))
    else:
        values.update(
            raw_b64url="YQ==", client_message_id="<local@example.com>", sender_email="user@example.com"
        )
    values[field] = value
    with pytest.raises(ValidationError):
        model.model_validate(values)


@pytest.mark.parametrize(
    "field,value",
    [
        ("in_reply_to", "not-a-message-id"),
        ("in_reply_to", "<a@example.com>\r\nInjected: yes"),
        ("references", ("<a@example.com>", "<bad id@example.com>")),
        ("references", ("<a@example.com>\x00",)),
    ],
)
def test_computed_reply_dao_rejects_invalid_thread_headers(*, field: str, value: object) -> None:
    """Direct reply construction rejects malformed or control-bearing threading tokens."""
    values: dict[str, object] = {
        "to": ("a@example.com",),
        "subject": "Topic",
        "in_reply_to": "<a@example.com>",
        "references": ("<a@example.com>",),
    }
    values[field] = value
    with pytest.raises(ValidationError):
        ComputedReplyHeadersDAO.model_validate(values)


@pytest.mark.parametrize(
    "field,value",
    [
        ("client_message_id", "not-a-message-id"),
        ("client_message_id", "<a@example.com>\n"),
        ("sender_email", "Alias <user@example.com>"),
        ("sender_email", "user@example.com\r\nBcc: other@example.com"),
    ],
)
def test_encoded_message_dao_rejects_invalid_sender_and_id(*, field: str, value: str) -> None:
    """Direct encoded construction cannot substitute an unsafe sender or Message-ID."""
    values: dict[str, object] = {
        "to": ("a@example.com",),
        "subject": "Topic",
        "raw_b64url": "YQ==",
        "client_message_id": "<a@example.com>",
        "sender_email": "user@example.com",
    }
    values[field] = value
    with pytest.raises(ValidationError):
        EncodedGmailMessageDAO.model_validate(values)


async def test_owned_google_and_gmail_pools_close_after_local_requests(
    *,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observe real vendor pools allocated by both owners and retired by repeated close."""
    clients: list[httpx.AsyncClient] = []
    original_init = httpx.AsyncClient.__init__

    def record_client(self: httpx.AsyncClient, **kwargs: object) -> None:
        """Observe allocation at the third-party boundary without replacing HTTP behavior."""
        original_init(self, **kwargs)  # type: ignore[arg-type]
        clients.append(self)

    async def google(request: web.Request) -> web.Response:
        """Serve both identity and mailbox metadata over actual loopback HTTP."""
        return web.json_response(
            {
                "sub": "subject",
                "email": "user@example.com",
                "email_verified": True,
                "emailAddress": "user@example.com",
            }
        )

    application = web.Application()
    application.router.add_route("GET", "/{path:.*}", google)
    async with TestServer(application) as server:
        monkeypatch.setattr(httpx.AsyncClient, "__init__", record_client)
        helper = GoogleAuthHelper(
            config=GoogleAuthClientConfigDAO(userinfo_url=str(server.make_url("/userinfo")))
        )
        client = GmailAPIClient(base_url=str(server.make_url("/")))
        try:
            await helper.fetch_userinfo(access_token="synthetic")
            await client.get_profile(access_token="synthetic")
            assert len(clients) == 2
            assert all(not pool.is_closed for pool in clients)
        finally:
            await helper.close()
            await client.close()
        await helper.close()
        await client.close()
        assert all(pool.is_closed for pool in clients)


def test_reply_headers_survive_rfc_folding() -> None:
    """Long references and Unicode subject round-trip through SMTP header folding."""
    references: tuple[str, ...] = tuple(f"<message-{index}@example.com>" for index in range(20))
    subject: str = "Re: " + "Résumé " * 30
    encoded = GmailMimeCodec.build_raw_message(
        sender_email="user@example.com",
        to=("other@example.com",),
        subject=subject,
        body="Reply",
        body_format="plain",
        in_reply_to=references[-1],
        references=references,
    )
    message = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(encoded.raw_b64url))
    assert str(message["Subject"]) == subject.strip()
    assert str(message["In-Reply-To"]) == references[-1]
    assert str(message["References"]).split() == list(references)
