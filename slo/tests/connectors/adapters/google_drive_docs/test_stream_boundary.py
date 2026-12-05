"""Real HTTP streaming boundaries for Drive byte-limit admission."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
from src.connectors.adapters.google_drive_docs.dao import GoogleDriveReadFileRequestDAO
from src.connectors.errors import ConnectorConfigError

# Bound for waiting on the refusal and on the server seeing the closed connection. Both happen at once on a
# quiet machine; 1 s expired on a loaded CI runner. Neither bound is what these tests prove.
_FAIR_WAIT_SECONDS: float = 10.0


@pytest.mark.parametrize("kind", ["media", "export", "document"])
async def test_oversized_chunk_closes_stream_before_provider_sends_remainder(*, kind: str) -> None:
    """Stop on the first over-limit chunk, not a transport-sized rebuffered chunk."""
    release = asyncio.Event()
    closed = asyncio.Event()
    calls: list[str] = []

    async def file(request: web.Request) -> web.StreamResponse:
        """Keep the remainder parked until the reader has enforced its byte bound."""
        calls.append(str(request.rel_url))
        if (
            kind != "document"
            and request.query.get("alt") != "media"
            and not request.path.endswith("/export")
        ):
            return web.json_response(
                {
                    "id": "file_1234567890",
                    "name": "note",
                    "size": "1",
                    "mimeType": "text/plain" if kind == "media" else "application/vnd.google-apps.document",
                }
            )
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(b"x" * (1025 if kind == "document" else 4))
        await release.wait()
        try:
            await response.write(b"remainder")
        except ConnectionResetError:
            closed.set()
        return response

    application = web.Application()
    application.router.add_get("/{tail:.*}", file)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(
            drive_base_url=str(server.make_url("/")), docs_base_url=str(server.make_url("/"))
        )
        try:
            async with asyncio.timeout(_FAIR_WAIT_SECONDS):
                with pytest.raises(
                    ConnectorConfigError,
                    match="document_json_too_large" if kind == "document" else "file_too_large",
                ):
                    if kind == "document":
                        from src.connectors.adapters.google_drive_docs.dao import GoogleDocsReadRequestDAO

                        await client.read_document(
                            access_token="token",
                            request=GoogleDocsReadRequestDAO(
                                document_id="doc_1234567890", max_response_bytes=1024
                            ),
                            granted_scopes=(),
                        )
                    else:
                        await client.read_file(
                            access_token="token",
                            request=GoogleDriveReadFileRequestDAO(file_id="file_1234567890", max_bytes=3),
                            granted_scopes=(),
                        )
            release.set()
            async with asyncio.timeout(_FAIR_WAIT_SECONDS):
                await closed.wait()
            assert len(calls) == (1 if kind == "document" else 2)
        finally:
            release.set()
            await client.close()
