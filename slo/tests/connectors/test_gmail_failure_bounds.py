"""Bounded real HTTP evidence for read limits and uncertain interrupted writes."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.connectors.adapters.gmail.client import GmailAPIClient
from src.connectors.errors import ConnectorTransportError, ConnectorUncertainWriteError


@pytest.mark.parametrize("operation", ["draft", "send", "reply"])
@pytest.mark.parametrize("failure", ["timeout", "interrupted"])
async def test_uncertain_write_transport_failure_has_one_post(operation: str, failure: str) -> None:
    """A dispatched draft, send or threaded reply is never replayed after lost acknowledgement."""
    calls: list[str] = []
    release = asyncio.Event()

    async def respond(request: web.Request) -> web.StreamResponse:
        """Accept the POST and withhold or interrupt the response body."""
        calls.append(request.method)
        if failure == "timeout":
            await release.wait()
            return web.Response()
        response = web.StreamResponse(headers={"Content-Length": "100"})
        await response.prepare(request)
        await response.write(b'{"id":')
        assert request.transport is not None
        request.transport.close()
        return response

    application = web.Application()
    application.router.add_post("/{path:.*}", respond)
    async with TestServer(application) as server:
        client = GmailAPIClient(base_url=str(server.make_url("/")).rstrip("/"), timeout_seconds=0.1)
        try:
            with pytest.raises(ConnectorUncertainWriteError) as caught:
                if operation == "draft":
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
                        thread_id="thread" if operation == "reply" else None,
                    )
            assert "uncertain" in str(caught.value)
            assert calls == ["POST"]
        finally:
            release.set()
            await client.close()


@pytest.mark.parametrize("failure", ["size", "json", "id", "metadata_count"])
async def test_read_bounds_reject_untrusted_response(failure: str) -> None:
    """Read failures remain transport errors, including metadata threads over 500 messages."""

    async def respond(request: web.Request) -> web.Response:
        """Return a single oversized or malformed provider response."""
        if failure == "size":
            return web.Response(body=b" " * (10 * 1024 * 1024 + 1))
        if failure == "json":
            return web.Response(text="not-json")
        if failure == "id":
            return web.json_response({"id": "../evil", "messages": []})
        return web.json_response(
            {"id": "thread", "messages": [{"id": "message", "threadId": "thread"}] * 501}
        )

    application = web.Application()
    application.router.add_get("/{path:.*}", respond)
    async with TestServer(application) as server:
        client = GmailAPIClient(base_url=str(server.make_url("/")).rstrip("/"))
        try:
            expected: str = {"size": "response_too_large", "metadata_count": "thread_too_large"}.get(
                failure, "malformed_provider_response"
            )
            with pytest.raises(ConnectorTransportError, match=expected):
                await client.get_thread_metadata(access_token="synthetic-token", thread_id="thread")
        finally:
            await client.close()


async def test_full_thread_preserves_total_and_caps_decoded_messages() -> None:
    """The full-thread result truthfully reports truncation without decoding beyond 100 messages."""

    async def respond(request: web.Request) -> web.Response:
        """Return 101 valid message envelopes."""
        return web.json_response(
            {
                "id": "thread",
                "messages": [
                    {"id": f"message{index}", "threadId": "thread", "payload": {}} for index in range(101)
                ],
            }
        )

    application = web.Application()
    application.router.add_get("/{path:.*}", respond)
    async with TestServer(application) as server:
        client = GmailAPIClient(base_url=str(server.make_url("/")).rstrip("/"))
        try:
            thread = await client.get_thread(
                access_token="synthetic-token", thread_id="thread", max_body_chars_per_message=256
            )
            assert thread.total_messages_in_thread == 101
            assert thread.message_count == len(thread.messages) == 100
            assert thread.messages_truncated is True
        finally:
            await client.close()
