"""Content-Length framing on the proxy's language-server side."""

import asyncio
import json
from typing import Final

from src.desktop.protocol import MAX_FRAME_BYTES as MAX_FRAME_BYTES

SERVER_MESSAGE_MAX_BYTES: Final[int] = 64 * 1024 * 1024
LSP_HEADER_MAX_BYTES: Final[int] = 8192
_HEADER_END: Final[bytes] = b"\r\n\r\n"


class LspFramingError(Exception):
    """The language server stream does not contain a valid LSP frame."""


async def read_lsp_message(*, reader: asyncio.StreamReader) -> dict[str, object] | None:
    """Read one UTF-8 JSON object, or return None at EOF between frames.

    Raises:
        LspFramingError: The header or body is invalid, oversized or truncated.
    """
    header = await _read_header(reader=reader)
    if header is None:
        return None
    length = _content_length(header=header)
    try:
        body = await reader.readexactly(length)
        message: object = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except (asyncio.IncompleteReadError, ValueError, RecursionError) as error:
        raise LspFramingError("Invalid LSP message body") from error
    if not isinstance(message, dict):
        raise LspFramingError("LSP message must be an object")
    return message


def encode_lsp_message(*, message: dict[str, object]) -> bytes:
    """Encode one server-bound LSP message with a byte-counted UTF-8 body."""
    body = json.dumps(message, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


async def _read_header(*, reader: asyncio.StreamReader) -> bytes | None:
    """Bound the header independently of the stream's buffer limit, without reading into the body."""
    header = bytearray()
    while len(header) < LSP_HEADER_MAX_BYTES:
        chunk = await reader.read(1)
        if not chunk:
            if not header:
                return None
            raise LspFramingError("Truncated LSP header")
        header.extend(chunk)
        if header.endswith(_HEADER_END):
            return bytes(header)
    raise LspFramingError("LSP header too large")


def _content_length(*, header: bytes) -> int:
    """Extract one decimal Content-Length from a bounded header."""
    lengths: list[bytes] = []
    for line in header[: -len(_HEADER_END)].split(b"\r\n"):
        name, separator, value = line.partition(b":")
        if separator and name.lower() == b"content-length":
            lengths.append(value.strip())
    if len(lengths) != 1 or not lengths[0].isdigit():
        raise LspFramingError("Expected one decimal LSP Content-Length")
    digits = lengths[0].lstrip(b"0") or b"0"
    if len(digits) > len(str(SERVER_MESSAGE_MAX_BYTES)):
        raise LspFramingError("LSP body too large")
    length = int(digits)
    if length > SERVER_MESSAGE_MAX_BYTES:
        raise LspFramingError("LSP body too large")
    return length


def _reject_constant(value: str) -> None:
    """Reject non-JSON numeric tokens accepted by Python's decoder by default."""
    raise ValueError(f"Invalid JSON constant: {value}")
