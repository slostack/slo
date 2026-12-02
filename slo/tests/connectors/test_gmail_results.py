"""Local HTTP evidence for Gmail's six public adapter result contracts."""

from __future__ import annotations

import base64
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from tests.connectors.test_gmail_journey import finalize_prepared
from tests.connectors.test_google_auth import build_google_context
from src.connectors.registry import ConnectorRegistry
from tests.connectors._fakes import FakeOAuthConnector


async def test_production_gmail_factory_and_custom_adapter_resolution() -> None:
    """Resolve the real builtin factory without an adapter reference and retain custom imports."""
    registry = ConnectorRegistry()
    adapter = registry.resolve(connector_id="gmail")
    custom = registry.resolve(
        connector_id="fake_oauth", adapter_ref="tests.connectors._fakes:FakeOAuthConnector"
    )
    try:
        assert isinstance(adapter, GmailConnectorAdapter)
        assert adapter.descriptor() == registry.get_builtin_descriptor(connector_id="gmail")
        assert {action.action_id for action in adapter.actions()} == {
            "gmail_search_messages",
            "gmail_get_message",
            "gmail_get_thread",
            "gmail_create_draft",
            "gmail_send_message",
            "gmail_reply_to_thread",
        }
        assert isinstance(custom, FakeOAuthConnector)
        assert "telegram" not in registry.builtin_names()
    finally:
        await adapter.close()
        await custom.close()


@pytest.mark.parametrize(
    "action_id,arguments,summary",
    [
        ("gmail_search_messages", {"query": "in:inbox"}, "Found 1 Gmail message(s)"),
        ("gmail_get_message", {"message_id": "message"}, "Retrieved Gmail message message"),
        ("gmail_get_thread", {"thread_id": "thread"}, "Retrieved Gmail thread thread (2/2 messages)"),
        (
            "gmail_create_draft",
            {"to": ["other@example.com"], "subject": "Topic", "body": ""},
            "Created Gmail draft draft",
        ),
        (
            "gmail_send_message",
            {"to": ["other@example.com"], "subject": "Topic", "body": "Hello"},
            "Sent Gmail message sent",
        ),
        (
            "gmail_reply_to_thread",
            {"thread_id": "thread", "body": "Reply"},
            "Replied to Gmail thread thread with message sent",
        ),
    ],
)
async def test_six_actions_return_exact_summaries_and_wire_results(
    *, action_id: str, arguments: dict[str, object], summary: str
) -> None:
    """Assert dates, deduplicated warnings, frozen writes and real reply metadata dispatch."""
    calls: list[tuple[str, str]] = []
    posts: list[dict[str, object]] = []
    date: str = "Fri, 28 Nov 2025 10:00:00 +0000"
    message: dict[str, object] = {
        "id": "message",
        "threadId": "thread",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "other@example.com"},
                {"name": "To", "value": "user@example.com"},
                {"name": "Subject", "value": "Topic"},
                {"name": "Message-ID", "value": "<original@example.com>"},
                {"name": "Date", "value": date},
                {"name": "Content-Type", "value": "text/plain; charset=ascii"},
            ],
            "body": {"data": base64.urlsafe_b64encode(b"\xff").decode("ascii")},
        },
    }

    async def respond(request: web.Request) -> web.Response:
        """Serve Google responses and retain exact submission bytes at the HTTP boundary."""
        calls.append((request.method, request.path))
        if request.method == "POST":
            posts.append(await request.json())
            if request.path.endswith("/drafts"):
                return web.json_response({"id": "draft", "message": {"id": "sent", "threadId": "thread"}})
            return web.json_response({"id": "sent", "threadId": "thread"})
        if request.path.endswith("/messages"):
            assert request.query["maxResults"] == "10"
            return web.json_response({"messages": [{"id": "message", "threadId": "thread"}]})
        if "/threads/" in request.path:
            if action_id == "gmail_reply_to_thread":
                assert request.query["format"] == "metadata"
                assert "References" in request.query.getall("metadataHeaders")
            return web.json_response({"id": "thread", "messages": [message, message]})
        return web.json_response(message)

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", respond)
    async with TestServer(application) as server:
        adapter = GmailConnectorAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        context = build_google_context()
        try:
            if action_id in {"gmail_create_draft", "gmail_send_message", "gmail_reply_to_thread"}:
                prepared = await adapter.prepare_action(
                    context=context, action_id=action_id, arguments=arguments
                )
                plan: dict[str, object] = json.loads(prepared.wire_plan_json)
                result = await adapter.execute(
                    context=context, action_id=action_id, prepared_action=finalize_prepared(prepared)
                )
                expected: dict[str, object] = {"raw": plan["raw_b64url"]}
                if action_id == "gmail_reply_to_thread":
                    expected["threadId"] = "thread"
                    assert len([call for call in calls if call[0] == "GET"]) == 1
                    from email import policy
                    from email.parser import BytesParser

                    mime = BytesParser(policy=policy.default).parsebytes(
                        base64.urlsafe_b64decode(str(plan["raw_b64url"]))
                    )
                    assert mime["In-Reply-To"] == "<original@example.com>"
                    assert mime["References"] == "<original@example.com>"
                    assert mime["Subject"] == "Re: Topic"
                assert posts == [{"message": expected} if action_id == "gmail_create_draft" else expected]
                assert result.reconciliation_ids["client_message_id"] == plan["client_message_id"]
            else:
                result = await adapter.execute(context=context, action_id=action_id, arguments=arguments)
                if action_id == "gmail_get_message":
                    assert result.data["date"] == date
                    assert result.warnings == ("invalid_charset_bytes_replaced",)
                else:
                    messages = result.data["messages"]
                    assert isinstance(messages, list)
                    assert messages[0]["date"] == date
                if action_id == "gmail_get_thread":
                    assert result.warnings == ("invalid_charset_bytes_replaced",)
            assert result.summary == summary
            assert result.write_outcome == "succeeded"
        finally:
            await adapter.close()
