"""Newline-delimited JSON over stdio, shared by the desktop helper and the session host.

Both processes speak one JSON object per line on stdout and read one per line from stdin
(113.a.2.1 §6.4, 113.a.2.4 §7.1). This module owns the byte-level mechanics: reserving stdout
for frames, writing whole lines one at a time, and splitting a request stream under a byte
limit. Each protocol owns its frame shapes and its size limit; this module knows neither.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from typing import Optional

from pydantic import BaseModel

__all__ = ["FrameLineReader", "FrameWriter", "JsonLineTooLargeError", "connect_stdin"]

_READ_CHUNK_BYTES: int = 64 * 1024
_STDOUT_DESCRIPTOR: int = 1
_STDERR_DESCRIPTOR: int = 2


class JsonLineTooLargeError(Exception):
    """A line is longer than the byte limit its reader or writer was built with."""

    def __init__(self, *, max_line_bytes: int) -> None:
        """Record the limit that was exceeded.

        Args:
            max_line_bytes (int): The limit in bytes, excluding the newline.
        """
        super().__init__(f"A JSON line is larger than {max_line_bytes} bytes.")
        self.max_line_bytes: int = max_line_bytes


class FrameLineReader:
    """Splits a request stream into lines of at most ``max_line_bytes``.

    WHAT: An oversized line is discarded while it streams in, so memory stays bounded at
        roughly ``max_line_bytes`` plus one read chunk. The caller hears about it once, after
        the line's newline has been consumed, and reading continues with the next line.
    WHO: The desktop helper's serve loop, the only reader of its stdin.
    WHEN: Once per request line, until end of input.
    """

    def __init__(self, *, reader: asyncio.StreamReader, max_line_bytes: int) -> None:
        """Bind the line splitter to a stream and its byte limit.

        Args:
            reader (asyncio.StreamReader): Stream connected to the process's stdin.
            max_line_bytes (int): Largest line accepted, excluding its newline.
        """
        self._reader: asyncio.StreamReader = reader
        self._max_line_bytes: int = max_line_bytes
        self._buffer: bytearray = bytearray()
        self._discarding: bool = False

    async def next_line(self) -> Optional[bytes]:
        """Return the next line without its newline, or None at end of input.

        Returns:
            Optional[bytes]: The line bytes, or None once stdin is closed and drained.

        Raises:
            JsonLineTooLargeError: The line is longer than the limit; it was consumed.
        """
        while True:
            newline_index: int = self._buffer.find(b"\n")
            if newline_index >= 0:
                return self._take_line(newline_index=newline_index)
            if len(self._buffer) > self._max_line_bytes:
                self._discarding = True
                self._buffer.clear()
            chunk: bytes = await self._reader.read(_READ_CHUNK_BYTES)
            if not chunk:
                return self._take_unterminated_line()
            self._buffer.extend(chunk)

    def _take_line(self, *, newline_index: int) -> bytes:
        """Remove the first complete line from the buffer and return it.

        Args:
            newline_index (int): Offset of the line's LF in the buffer.

        Returns:
            bytes: The line without its LF.

        Raises:
            JsonLineTooLargeError: The line was discarded or is over the limit.
        """
        line: bytes = bytes(self._buffer[:newline_index])
        del self._buffer[: newline_index + 1]
        if self._discarding or len(line) > self._max_line_bytes:
            self._discarding = False
            raise JsonLineTooLargeError(max_line_bytes=self._max_line_bytes)
        return line

    def _take_unterminated_line(self) -> Optional[bytes]:
        """Return the final line when input ends without a newline.

        Returns:
            Optional[bytes]: The unterminated bytes, or None when nothing is left.

        Raises:
            JsonLineTooLargeError: Input ended inside an oversized line.
        """
        if self._discarding:
            self._discarding = False
            self._buffer.clear()
            raise JsonLineTooLargeError(max_line_bytes=self._max_line_bytes)
        if not self._buffer:
            return None
        line: bytes = bytes(self._buffer)
        self._buffer.clear()
        return line


class FrameWriter:
    """Writes frames to one protocol descriptor, one JSON object per line.

    WHAT: Serializes each frame, checks the byte limit and writes the whole line. Writes are
        serialized, so frames from concurrent tasks never interleave. A write that is cancelled
        keeps the lock until its bytes are out, so the next frame starts on a fresh line.
    WHO: The desktop helper's router and follow tasks share one writer; the session host's
        frame writer shares another. Each process creates its writer once, at startup.
    WHEN: Created once, before any collaborator writes a frame.
    """

    def __init__(self, *, descriptor: int, max_line_bytes: int) -> None:
        """Bind the writer to a descriptor that carries only frames.

        Args:
            descriptor (int): Writable descriptor reserved for the protocol.
            max_line_bytes (int): Largest encoded frame, excluding its newline.
        """
        self._descriptor: int = descriptor
        self._max_line_bytes: int = max_line_bytes
        self._lock: asyncio.Lock = asyncio.Lock()

    @classmethod
    def for_process_stdout(cls, *, max_line_bytes: int) -> FrameWriter:
        """Reserve the process's stdout for frames and send every other write to stderr.

        The real stdout descriptor is duplicated for frames. Descriptor 1 and ``sys.stdout``
        are then pointed at stderr, so output from C code and from Python code both stay
        off the protocol.

        Args:
            max_line_bytes (int): Largest encoded frame, excluding its newline.

        Returns:
            FrameWriter: Writer on the reserved stdout descriptor.
        """
        sys.stdout.flush()
        frame_descriptor: int = os.dup(_STDOUT_DESCRIPTOR)
        os.dup2(_STDERR_DESCRIPTOR, _STDOUT_DESCRIPTOR)
        sys.stdout = sys.stderr
        return cls(descriptor=frame_descriptor, max_line_bytes=max_line_bytes)

    async def write(self, *, frame: BaseModel) -> None:
        """Write one frame as a single line.

        Args:
            frame (BaseModel): The frame to encode and write.

        Raises:
            JsonLineTooLargeError: The encoded frame exceeds the limit; nothing is written.
        """
        encoded: bytes = frame.model_dump_json().encode("utf-8")
        if len(encoded) > self._max_line_bytes:
            raise JsonLineTooLargeError(max_line_bytes=self._max_line_bytes)
        async with self._lock:
            write_task: asyncio.Task[None] = asyncio.create_task(
                asyncio.to_thread(_write_all, descriptor=self._descriptor, data=encoded + b"\n")
            )
            try:
                await asyncio.shield(write_task)
            except asyncio.CancelledError:
                await _settle_unfinished_write(write_task=write_task)
                raise


async def _settle_unfinished_write(*, write_task: asyncio.Task[None]) -> None:
    """Wait for a write whose caller was cancelled, then retrieve its outcome.

    The writer lock must outlive the thread's write. Releasing it earlier lets the next frame
    start while these bytes are still going out, and the two interleave on the descriptor.
    The wait ignores further cancellation for the same reason; the caller re-raises its own.

    Args:
        write_task (asyncio.Task[None]): The thread write that keeps running after its caller
            was cancelled.
    """
    while not write_task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({write_task})
    if not write_task.cancelled():
        # The caller is already cancelled and has no one to report a failed write to.
        write_task.exception()


def _write_all(*, descriptor: int, data: bytes) -> None:
    """Write every byte of ``data`` to ``descriptor``, retrying short writes.

    Args:
        descriptor (int): Writable descriptor.
        data (bytes): Bytes to write.
    """
    view: memoryview = memoryview(data)
    while view:
        written: int = os.write(descriptor, view)
        view = view[written:]


async def connect_stdin() -> asyncio.StreamReader:
    """Attach the process's stdin to an asyncio stream.

    Returns:
        asyncio.StreamReader: Reader over stdin; it reaches EOF when the parent closes the pipe.
    """
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    reader: asyncio.StreamReader = asyncio.StreamReader()
    await loop.connect_read_pipe(
        protocol_factory=lambda: asyncio.StreamReaderProtocol(reader), pipe=sys.stdin
    )
    return reader
