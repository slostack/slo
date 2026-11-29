"""Journeys for the shared stdio frame writer (113.a.2.1 §6.4, 113.a.2.4 §7.1).

Each test writes to a real pipe, so the bytes a reader receives are the bytes the OS
accepted. Nothing is patched.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from pydantic import BaseModel

from src.utils.json_line_stdio import FrameLineReader, FrameWriter, JsonLineTooLargeError

LARGE_PAYLOAD_BYTES: int = 4 * 1024 * 1024
"""Bigger than a pipe buffer, so a write blocks until someone reads."""

WAIT_SECONDS: float = 20.0


class PayloadFrame(BaseModel):
    """A frame that carries one string, so tests control the encoded size."""

    payload: str


def _read_until_end_of_file(*, descriptor: int) -> bytes:
    """Read a descriptor until its writing end is closed.

    Args:
        descriptor (int): Readable pipe descriptor.

    Returns:
        bytes: Every byte written to the pipe.
    """
    chunks: list[bytes] = []
    while True:
        chunk: bytes = os.read(descriptor, 64 * 1024)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


class TestFrameWriterCancellation:
    """A cancelled write must not let the next frame interleave with its bytes."""

    async def test_next_frame_starts_on_a_fresh_line_after_a_cancelled_write(self) -> None:
        """Cancel a write blocked on a full pipe, write another frame, and read two whole lines."""
        read_descriptor, write_descriptor = os.pipe()
        writer: FrameWriter = FrameWriter(descriptor=write_descriptor, max_line_bytes=LARGE_PAYLOAD_BYTES * 2)
        large_frame: PayloadFrame = PayloadFrame(payload="a" * LARGE_PAYLOAD_BYTES)
        small_frame: PayloadFrame = PayloadFrame(payload="b")

        # No reader yet: the large write blocks inside the thread once the pipe is full.
        cancelled_write: asyncio.Task[None] = asyncio.create_task(writer.write(frame=large_frame))
        await asyncio.sleep(0.2)
        cancelled_write.cancel()
        drain: asyncio.Task[bytes] = asyncio.create_task(
            asyncio.to_thread(_read_until_end_of_file, descriptor=read_descriptor)
        )
        next_write: asyncio.Task[None] = asyncio.create_task(writer.write(frame=small_frame))

        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(WAIT_SECONDS):
                await cancelled_write
        async with asyncio.timeout(WAIT_SECONDS):
            await next_write
        os.close(write_descriptor)
        received: bytes = await asyncio.wait_for(drain, timeout=WAIT_SECONDS)
        os.close(read_descriptor)

        lines: list[str] = received.decode("utf-8").splitlines()
        assert [json.loads(line) for line in lines] == [
            {"payload": "a" * LARGE_PAYLOAD_BYTES},
            {"payload": "b"},
        ]


class TestFrameLineReaderLimit:
    """Oversized request lines are reported once and reading continues with the next line."""

    async def test_oversized_line_is_reported_then_the_next_line_is_read(self, tmp_path: Path) -> None:
        """A line over the limit raises once; the following line is still returned."""
        stream: asyncio.StreamReader = asyncio.StreamReader()
        stream.feed_data(b"x" * 64 + b"\n" + b"ok\n")
        stream.feed_eof()
        lines: FrameLineReader = FrameLineReader(reader=stream, max_line_bytes=16)

        with pytest.raises(JsonLineTooLargeError) as caught:
            await lines.next_line()
        next_line: bytes | None = await lines.next_line()

        assert caught.value.max_line_bytes == 16
        assert next_line == b"ok"
