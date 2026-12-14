"""Bridge one worktree's language server between the main and LSP wires."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol

from pydantic import BaseModel, JsonValue

from src.desktop.language_servers.catalog import LanguageServerCatalog, LanguageServerNotInstalledError
from src.desktop.language_servers.dao import LanguageServerId, LanguageServerLanguage
from src.desktop.language_servers.lsp_framing import LspFramingError, encode_lsp_message, read_lsp_message
from src.desktop.language_servers.owned_process_group import OWNED_GROUP_TERM_GRACE_SECONDS, OwnedProcessGroup
from src.desktop.language_servers.silence_watchdog import SilenceWatchdog
from src.desktop.protocol import MAX_FRAME_BYTES, DesktopRequestError
from src.utils.json_line_stdio import FrameLineReader, FrameWriter, JsonLineTooLargeError

NODE_WATCHDOG_SILENCE_SECONDS: Final[float] = 45.0
PROXY_SHUTDOWN_ANSWER_SECONDS: Final[float] = 0.8
PROXY_SERVER_EXIT_SECONDS: Final[float] = 0.4
SERVER_INPUT_MAX_BYTES: Final[int] = 16 * 1024 * 1024
_SHUTDOWN_ID: Final[str] = "slo-proxy:shutdown"

ProxyFailureCode = Literal[
    "server_not_installed",
    "server_exited",
    "server_stalled",
    "protocol_error",
    "session_not_found",
    "workspace_unavailable",
]


class ProxyFailedFrameDAO(BaseModel):
    """A terminal failure on the main wire."""

    frame: Literal["failed"] = "failed"
    code: ProxyFailureCode


class _ReadyServerDAO(BaseModel):
    """Server identity and its managed version, when one is known."""

    server_id: LanguageServerId
    version: str | None


class _ProxyReadyFrameDAO(BaseModel):
    """The launched server and its initial workspace configuration."""

    frame: Literal["ready"] = "ready"
    worktree_root: str
    server: _ReadyServerDAO
    external_source_roots: list[str]
    server_settings: dict[str, JsonValue]


class _LspFrameDAO(BaseModel):
    """One JSON-RPC message on the main wire."""

    frame: Literal["lsp"] = "lsp"
    message: dict[str, object]


class LocalMethod(Protocol):
    """An async proxy-owned handler of a reserved ``slo/`` request."""

    async def __call__(self, *, params: dict[str, Any]) -> dict[str, Any]: ...


class _ProxyFailure(Exception):
    """An origin-specific error with a stable wire code."""

    def __init__(self, *, code: ProxyFailureCode) -> None:
        super().__init__(code)
        self.code = code


class LanguageServerProxy:
    """Launch one server under the CLI's lock and own its group until the wire stops."""

    def __init__(
        self,
        *,
        worktree: Path,
        language: LanguageServerLanguage,
        catalog: LanguageServerCatalog,
        watchdog_silence_seconds: float,
        local_methods: Mapping[str, LocalMethod] = MappingProxyType({}),
        external_source_roots: tuple[Path, ...] = (),
    ) -> None:
        self._worktree = worktree
        self._language = language
        self._catalog = catalog
        self._watchdog_silence_seconds = watchdog_silence_seconds
        self._local_methods = local_methods
        self._external_source_roots = external_source_roots
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        """Use the same shutdown path as EOF after SIGTERM or SIGHUP."""
        self._stop.set()

    async def serve(self, *, stdin: asyncio.StreamReader, writer: FrameWriter) -> int:
        """Write ready after launch, then relay frames until stop, EOF, or failure."""
        try:
            if not self._stop.is_set():
                await self._serve_group(stdin=stdin, writer=writer)
        except BrokenPipeError:
            return 0
        except _ProxyFailure as error:
            try:
                await writer.write(frame=ProxyFailedFrameDAO(code=error.code))
            except BrokenPipeError:
                return 0
            return 1
        return 0

    async def _serve_group(self, *, stdin: asyncio.StreamReader, writer: FrameWriter) -> None:
        entry = self._catalog.server_for(language=self._language)
        version = entry.pinned_version if self._catalog.is_managed_ready(server_id=entry.server_id) else None
        try:
            group = await OwnedProcessGroup.spawn(
                argv=self._catalog.launch_argv(server_id=entry.server_id),
                cwd=self._worktree,
                environment=None,
                with_stdin=True,
                merge_stderr=False,
            )
        except LanguageServerNotInstalledError as error:
            raise _ProxyFailure(code="server_not_installed") from error
        except OSError as error:
            raise _ProxyFailure(code="server_exited") from error

        def expire() -> None:
            group.kill_group_now()
            os._exit(0)

        watchdog = SilenceWatchdog(silence_seconds=self._watchdog_silence_seconds, on_silence=expire)
        watchdog.start()
        try:
            await writer.write(
                frame=_ProxyReadyFrameDAO(
                    worktree_root=str(self._worktree),
                    server=_ReadyServerDAO(server_id=entry.server_id, version=version),
                    external_source_roots=list(map(str, self._external_source_roots)),
                    server_settings=self._catalog.server_settings(
                        server_id=entry.server_id, worktree=self._worktree
                    ),
                )
            )
            connection = _ProxyConnection(group=group, writer=writer, local_methods=self._local_methods)
            await connection.relay(stdin=stdin, stop=self._stop, watchdog=watchdog)
        finally:
            await group.terminate(grace_seconds=OWNED_GROUP_TERM_GRACE_SECONDS)


class _ProxyConnection:
    """Own the concurrent readers and byte-bounded server input for one launch."""

    def __init__(
        self, *, group: OwnedProcessGroup, writer: FrameWriter, local_methods: Mapping[str, LocalMethod]
    ) -> None:
        server_input = group.leader_input
        assert server_input is not None
        self._group = group
        self._server_input = server_input
        self._writer = writer
        self._local_methods = local_methods
        self._input: asyncio.Queue[bytes] = asyncio.Queue()
        self._queued_bytes = 0
        self._initialized = False
        self._stopping = False
        self._shutdown_answered = asyncio.Event()

    async def relay(
        self, *, stdin: asyncio.StreamReader, stop: asyncio.Event, watchdog: SilenceWatchdog
    ) -> None:
        """Race the wire pumps, owner stop and leader exit; only a requested stop sends shutdown."""
        main = asyncio.create_task(self._read_main(stdin=stdin, watchdog=watchdog))
        server = asyncio.create_task(self._read_server())
        sending = asyncio.create_task(self._send_to_server())
        leader = asyncio.create_task(self._group.wait_leader())
        stopping = asyncio.create_task(stop.wait())
        tasks = (main, server, sending, leader, stopping)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if stopping in done or (main in done and main.exception() is None):
                main.cancel()
                await self._shutdown(sending=sending)
                return
            for task in (main, server, sending):
                if task in done:
                    task.result()
            raise _ProxyFailure(code="server_exited")
        finally:
            # Kill first: a FrameWriter thread might be blocked on unread main stdout.
            await self._group.terminate(grace_seconds=OWNED_GROUP_TERM_GRACE_SECONDS)
            self._server_input.close()
            for owned_task in tasks:
                owned_task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _read_main(self, *, stdin: asyncio.StreamReader, watchdog: SilenceWatchdog) -> None:
        lines = FrameLineReader(reader=stdin, max_line_bytes=MAX_FRAME_BYTES)
        while True:
            try:
                line = await lines.next_line()
                if line is None:
                    return
                frame = json.loads(line.decode("utf-8"), parse_constant=_reject_json_constant)
                if not isinstance(frame, dict):
                    raise ValueError("Expected a frame object")
                if frame.get("frame") == "ping":
                    watchdog.frame_received()
                    continue
                message = frame.get("message")
                if frame.get("frame") != "lsp" or not isinstance(message, dict):
                    raise ValueError("Expected an LSP frame")
                # Reject decoder overflows such as 1e999 before they reach either JSON encoder.
                encoded = encode_lsp_message(message=message)
            except (JsonLineTooLargeError, ValueError, RecursionError) as error:
                raise _ProxyFailure(code="protocol_error") from error
            watchdog.frame_received()
            method = message.get("method")
            if isinstance(method, str) and method.startswith("slo/"):
                await self._answer_local(method=method, message=message)
                continue
            if _is_proxy_id(message.get("id")):
                continue
            if method == "initialize" and not self._initialized:
                self._initialized = True
                params = message.get("params")
                message["params"] = {**(params if isinstance(params, dict) else {}), "processId": os.getpid()}
                encoded = encode_lsp_message(message=message)
            self._enqueue(encoded=encoded)

    async def _answer_local(self, *, method: str, message: dict[str, Any]) -> None:
        if "id" not in message:
            return
        request_id = message["id"]
        handler = self._local_methods.get(method)
        if not isinstance(request_id, str) or not request_id.startswith("slo-main:"):
            response = _rpc_error(request_id=request_id, code=-32600, message="Invalid Request")
        elif handler is None:
            response = _rpc_error(request_id=request_id, code=-32601, message="Method not found")
        else:
            params = message.get("params", {})
            if not isinstance(params, dict):
                response = _rpc_error(request_id=request_id, code=-32602, message="Invalid params")
            else:
                try:
                    result = await handler(params=params)
                    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
                except DesktopRequestError as error:
                    response = _rpc_error(
                        request_id=request_id,
                        code=-32001,
                        message=error.error.message,
                        data={"code": error.error.code},
                    )
        await self._forward_to_main(message=response)

    async def _read_server(self) -> None:
        try:
            while (message := await read_lsp_message(reader=self._group.leader_output)) is not None:
                request_id = message.get("id")
                if _is_proxy_id(request_id):
                    if request_id == _SHUTDOWN_ID and "method" not in message:
                        self._shutdown_answered.set()
                    continue
                if not self._stopping:
                    await self._forward_to_main(message=message)
        except LspFramingError as error:
            raise _ProxyFailure(code="server_exited") from error

    async def _forward_to_main(self, *, message: dict[str, object]) -> None:
        try:
            await self._writer.write(frame=_LspFrameDAO(message=message))
        except JsonLineTooLargeError:
            if "id" not in message:
                return
            error = _rpc_error(request_id=message["id"], code=-32603, message="Internal error")
            if "method" in message:
                self._enqueue(encoded=encode_lsp_message(message=error))
            else:
                # A pathological id itself might not fit; even the fallback must obey the wire limit.
                with suppress(JsonLineTooLargeError):
                    await self._writer.write(frame=_LspFrameDAO(message=error))

    def _enqueue(self, *, encoded: bytes) -> None:
        if self._queued_bytes + len(encoded) > SERVER_INPUT_MAX_BYTES:
            raise _ProxyFailure(code="server_stalled")
        self._queued_bytes += len(encoded)
        self._input.put_nowait(encoded)

    async def _send_to_server(self) -> None:
        try:
            while True:
                frame = await self._input.get()
                self._server_input.write(frame)
                await self._server_input.drain()
                self._queued_bytes -= len(frame)
        except (BrokenPipeError, ConnectionResetError) as error:
            raise _ProxyFailure(code="server_exited") from error

    async def _shutdown(self, *, sending: asyncio.Task[None]) -> None:
        self._stopping = True
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
        with suppress(BrokenPipeError, ConnectionResetError, TimeoutError):
            async with asyncio.timeout(PROXY_SHUTDOWN_ANSWER_SECONDS):
                self._send_control(message={"method": "shutdown", "id": _SHUTDOWN_ID})
                await self._shutdown_answered.wait()
        with suppress(BrokenPipeError, ConnectionResetError, TimeoutError):
            self._send_control(message={"method": "exit"})
            self._server_input.close()
            await asyncio.wait_for(self._group.wait_leader(), timeout=PROXY_SERVER_EXIT_SECONDS)

    def _send_control(self, *, message: dict[str, object]) -> None:
        self._server_input.write(encode_lsp_message(message={"jsonrpc": "2.0", **message}))


def _is_proxy_id(value: object) -> bool:
    return isinstance(value, str) and value.startswith("slo-proxy:")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _rpc_error(
    *, request_id: object, code: int, message: str, data: dict[str, str] | None = None
) -> dict[str, object]:
    error: dict[str, object] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}
