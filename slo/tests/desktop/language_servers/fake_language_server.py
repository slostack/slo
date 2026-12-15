"""Scriptable Content-Length server used by real process and proxy tests.

FAKE_LS_MODE selects comma-separated behaviors (normal by default). When set,
FAKE_LS_PID_DIR receives server.pid, grandchild.pid, and methods.jsonl.
FAKE_LS_LOG can override the JSON-lines log path.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import BinaryIO, NoReturn

_OVERSIZED_TEXT = "x" * (3 * 1024 * 1024)
_OUTPUT_LOCK = threading.Lock()


def _write_pid(*, pid_file: Path) -> None:
    """Publish our PID atomically after installing any signal handlers."""
    pending = pid_file.with_suffix(".tmp")
    pending.write_text(f"{os.getpid()}\n", encoding="ascii")
    pending.replace(pid_file)


def _park() -> NoReturn:
    """Stay alive without reading input until the test signals this process."""
    while True:
        signal.pause()


def _read_message(*, stream: BinaryIO) -> dict[str, object] | None:
    """Read one LSP message from the proxy, or return None on EOF."""
    content_length: int | None = None
    while (line := stream.readline()) != b"\r\n":
        if not line:
            return None
        name, value = line.split(b":", maxsplit=1)
        if name.lower() == b"content-length":
            content_length = int(value)
    assert content_length is not None, "Missing Content-Length"
    message = json.loads(stream.read(content_length))
    assert isinstance(message, dict), "Expected a JSON-RPC object"
    return message


def _write_message(*, message: dict[str, object]) -> None:
    """Send one complete JSON-RPC frame without interleaving with flood output."""
    body = json.dumps({"jsonrpc": "2.0", **message}).encode(encoding="utf-8")
    with _OUTPUT_LOCK:
        sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode(encoding="ascii"))
        sys.stdout.buffer.write(body)
        sys.stdout.buffer.flush()


def _log_message(*, message: dict[str, object], log_path: Path | None) -> None:
    """Record incoming methods and initialize.processId, or the client's response."""
    if log_path is None:
        return
    entry: dict[str, object] = {"method": message["method"]} if "method" in message else message
    if message.get("method") == "initialize":
        params = message.get("params")
        entry["processId"] = params.get("processId") if isinstance(params, dict) else None
    with log_path.open(mode="a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


def _request_result(*, method: object, oversized: bool) -> object:
    """Build the fixture's initialize capabilities, hover, or null response."""
    if method == "initialize":
        return {"capabilities": {"hoverProvider": True, "textDocumentSync": 2}}
    if method == "shutdown":
        return None
    if oversized or method == "textDocument/hover":
        return {"contents": {"kind": "markdown", "value": _OVERSIZED_TEXT if oversized else "Fake hover"}}
    return None


def _serve(*, modes: set[str], log_path: Path | None) -> None:
    """Serve fixture responses until the proxy requests exit or closes stdin."""
    while (message := _read_message(stream=sys.stdin.buffer)) is not None:
        _log_message(message=message, log_path=log_path)
        method = message.get("method")
        if method in ("shutdown", "exit") and "ignore-shutdown" in modes:
            continue
        if method == "exit" or (method == "fixture/exit" and "exit-on-request" in modes):
            return
        if method is None or "id" not in message:
            continue
        if "bad-framing" in modes:
            with _OUTPUT_LOCK:
                sys.stdout.buffer.write(b"Content-Type: application/json\r\n\r\n{}")
                sys.stdout.buffer.flush()
            _park()  # Keep the leader alive so the proxy must detect the bad header.
        result = _request_result(method=method, oversized="huge-response" in modes)
        _write_message(message={"id": message["id"], "result": result})
        if method != "initialize":
            continue
        if "crash-after-initialize" in modes:
            sys.exit(1)
        if "huge-notification" in modes:
            _write_message(message={"method": "window/logMessage", "params": {"message": _OVERSIZED_TEXT}})
        if "ask-client" in modes:
            _write_message(
                message={
                    "id": "fake:ask-client",
                    "method": "workspace/configuration",
                    "params": {
                        "items": [
                            {"section": _OVERSIZED_TEXT},
                        ]
                    },
                }
            )
        if "stop-reading" in modes:
            _park()
    if "ignore-eof" in modes:
        _park()


def _flood() -> None:
    """Keep producing notifications until the pipe fills or its reader goes away."""
    try:
        while True:
            _write_message(
                message={"method": "window/logMessage", "params": {"type": 3, "message": "x" * 4096}}
            )
    except BrokenPipeError:
        pass


def main() -> None:
    """Start the selected subprocess behaviors and serve framed stdin until exit."""
    pid_dir_name = os.environ.get("FAKE_LS_PID_DIR")
    pid_dir = Path(pid_dir_name) if pid_dir_name else None
    if pid_dir is not None:
        pid_dir.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:] == ["--grandchild"]:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if pid_dir is not None:
            _write_pid(pid_file=pid_dir / "grandchild.pid")
        _park()

    modes = set(os.environ.get("FAKE_LS_MODE", "normal").split(","))
    if pid_dir is not None and os.getpid() == os.getpgrp():
        # Record the group before creating any descendants, even if startup fails.
        _write_pid(pid_file=pid_dir / "server.pgid")
    if "spawn-grandchild" in modes:
        subprocess.Popen(args=[sys.executable, __file__, "--grandchild"], stdin=subprocess.DEVNULL)
    if pid_dir is not None:
        _write_pid(pid_file=pid_dir / "server.pid")
    if "flood" in modes:
        threading.Thread(target=_flood, daemon=True).start()
    log_name = os.environ.get("FAKE_LS_LOG")
    log_path = Path(log_name) if log_name else pid_dir / "methods.jsonl" if pid_dir is not None else None
    _serve(modes=modes, log_path=log_path)


if __name__ == "__main__":
    main()
