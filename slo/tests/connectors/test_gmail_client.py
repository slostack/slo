"""Real local HTTP tests for Gmail read bounds and single-attempt write uncertainty."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.connectors.errors import ConnectorTransportError, ConnectorUncertainWriteError


@pytest.mark.parametrize("action", ["draft", "send", "reply"])
@pytest.mark.parametrize(
    "failure", ["503", "json", "id", "size", "nonobject", "missing", "message_id", "thread_id"]
)
async def test_gmail_uncertain_writes_malformed_200(action: str, failure: str) -> None:
    """Every uncertain acknowledgement preserves a reconciliation ID with exactly one POST."""
    from src.connectors.adapters.gmail.client import GmailAPIClient, GmailUncertainWriteError

    calls: list[str] = []

    async def respond(request: web.Request) -> web.Response:
        """Record a single submission and emit an uncertain acknowledgement."""
        calls.append(request.method)
        if failure == "503":
            return web.Response(status=503)
        if failure == "json":
            return web.Response(text="broken")
        if failure == "size":
            return web.Response(body=b" " * (10 * 1024 * 1024 + 1))
        if failure == "nonobject":
            return web.json_response([])
        if failure == "missing":
            return web.json_response({})
        message: dict[str, object] = {"id": "message", "threadId": "thread"}
        if failure == "message_id":
            message["id"] = "../evil"
        if failure == "thread_id":
            message["threadId"] = "../evil"
        if failure == "id":
            message["id"] = "../evil"
        if action == "draft":
            return web.json_response({"id": "../evil" if failure == "id" else "draft", "message": message})
        return web.json_response(message)

    application = web.Application()
    application.router.add_post("/{path:.*}", respond)
    async with TestServer(application) as server:
        client = GmailAPIClient(base_url=str(server.make_url("/")).rstrip("/"))
        try:
            with pytest.raises(ConnectorUncertainWriteError) as caught:
                if action == "draft":
                    await client.create_draft(
                        access_token="synthetic-token",
                        raw_b64url="ZW1haWw=",
                        client_message_id="<local@example.com>",
                    )
                else:
                    await client.send_message(
                        access_token="synthetic-token",
                        raw_b64url="ZW1haWw=",
                        client_message_id="<local@example.com>",
                        thread_id="thread" if action == "reply" else None,
                    )
            assert isinstance(caught.value, GmailUncertainWriteError)
            assert caught.value.client_message_id == "<local@example.com>"
            assert "Do not blindly resend" in caught.value.verification_hint
            assert calls == ["POST"]
        finally:
            await client.close()


async def test_gmail_hostile_search_id_prevents_metadata_get() -> None:
    """Validate the entire list before issuing any metadata request."""
    from src.connectors.adapters.gmail.client import GmailAPIClient, GmailUncertainWriteError

    paths: list[str] = []

    async def respond(request: web.Request) -> web.Response:
        """Return a hostile second ID after a valid first ID."""
        paths.append(request.path)
        return web.json_response(
            {"messages": [{"id": "valid", "threadId": "thread"}, {"id": "../evil", "threadId": "thread"}]}
        )

    application = web.Application()
    application.router.add_get("/{path:.*}", respond)
    async with TestServer(application) as server:
        client = GmailAPIClient(base_url=str(server.make_url("/")).rstrip("/"))
        try:
            with pytest.raises(ConnectorTransportError, match="malformed_provider_response"):
                await client.search_messages(
                    access_token="synthetic-token",
                    query="in:inbox",
                    max_results=10,
                    page_token=None,
                    include_spam_trash=False,
                )
            assert paths == ["/gmail/v1/users/me/messages"]
        finally:
            await client.close()


@pytest.mark.parametrize("action", ["draft", "send", "reply"])
async def test_gmail_post_dispatch_cancel_is_not_retried(action: str) -> None:
    """Cancellation propagates after one dispatched POST without replay."""
    from src.connectors.adapters.gmail.client import GmailAPIClient, GmailUncertainWriteError

    dispatched: asyncio.Event = asyncio.Event()
    release: asyncio.Event = asyncio.Event()
    calls: list[str] = []

    async def respond(request: web.Request) -> web.Response:
        """Wait for the test to settle the cancelled sender."""
        calls.append(request.method)
        dispatched.set()
        await release.wait()
        return web.json_response({"id": "message", "threadId": "thread"})

    application = web.Application()
    application.router.add_post("/{path:.*}", respond)
    async with TestServer(application) as server:
        client = GmailAPIClient(base_url=str(server.make_url("/")).rstrip("/"))
        submission = (
            client.create_draft(
                access_token="synthetic-token", raw_b64url="ZW1haWw=", client_message_id="<local@example.com>"
            )
            if action == "draft"
            else client.send_message(
                access_token="synthetic-token",
                raw_b64url="ZW1haWw=",
                client_message_id="<local@example.com>",
                thread_id="thread" if action == "reply" else None,
            )
        )
        task = asyncio.create_task(submission)
        try:
            await asyncio.wait_for(dispatched.wait(), timeout=3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert calls == ["POST"]
        finally:
            release.set()
            await client.close()
