import asyncio

import pytest

from src.desktop.language_servers import lsp_framing
from src.desktop.protocol import MAX_FRAME_BYTES


def _stream(*, data: bytes) -> asyncio.StreamReader:
    """Build a stream with the same EOF and exact-read semantics as server stdout."""
    stream = asyncio.StreamReader()
    stream.feed_data(data)
    stream.feed_eof()
    return stream


def test_a37_proxy_frame_budget_matches_desktop_protocol() -> None:
    assert getattr(lsp_framing, "MAX_FRAME_BYTES", None) == MAX_FRAME_BYTES == 2_097_152


@pytest.mark.asyncio
async def test_a37_reads_adjacent_frames_and_counts_utf8_bytes() -> None:
    message = {"jsonrpc": "2.0", "method": "log", "params": {"text": "☃"}}
    encoded = lsp_framing.encode_lsp_message(message=message)
    header, separator, body = encoded.partition(b"\r\n\r\n")
    assert separator and header == f"Content-Length: {len(body)}".encode("ascii")
    raw_utf8 = '{"text":"☃"}'.encode("utf-8")
    stream = _stream(data=encoded + f"content-length: {len(raw_utf8)}\r\n\r\n".encode("ascii") + raw_utf8)
    assert await lsp_framing.read_lsp_message(reader=stream) == message
    assert await lsp_framing.read_lsp_message(reader=stream) == {"text": "☃"}
    assert await lsp_framing.read_lsp_message(reader=stream) is None


@pytest.mark.asyncio
async def test_a37_rejects_oversized_header_without_waiting_for_a_separator() -> None:
    stream = asyncio.StreamReader()
    stream.feed_data(b"X: " + b"a" * 8192)
    with pytest.raises(lsp_framing.LspFramingError, match="header too large"):
        await asyncio.wait_for(lsp_framing.read_lsp_message(reader=stream), timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        b"Content-Type: application/json\r\n\r\n{}",
        b"Content-Length: 67108865\r\n\r\n",
        b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}",
        b"Content-Length: -1\r\n\r\n",
        b"Content-Length: 2\r\nX: " + b"a" * 8192 + b"\r\n\r\n{}",
        b"Content-Length: 2\r\n",
        b"Content-Length: 2\r\n\r\n{",
        b"Content-Length: 2\r\n\r\n[]",
        b"Content-Length: 2\r\n\r\n{?",
        b'Content-Length: 9\r\n\r\n{"a":NaN}',
    ],
)
async def test_a37_rejects_invalid_lsp_frames(data: bytes) -> None:
    with pytest.raises(lsp_framing.LspFramingError):
        await lsp_framing.read_lsp_message(reader=_stream(data=data))
