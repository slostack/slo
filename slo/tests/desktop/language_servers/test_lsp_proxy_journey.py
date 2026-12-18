"""Real CLI proxy: JSON lines in, Content-Length server messages out and back."""

import asyncio
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from textwrap import dedent
from typing import BinaryIO
from uuid import uuid4

import pytest

from src.desktop.language_servers.owned_process_group import OWNED_GROUP_TERM_GRACE_SECONDS
from src.desktop.language_servers.proxy import PROXY_SERVER_EXIT_SECONDS, PROXY_SHUTDOWN_ANSWER_SECONDS
from tests.desktop.language_servers.conftest import (
    LSP_HANG_GUARD_SECONDS,
    WATCHDOG_CLEANUP_ALLOWANCE_SECONDS,
    WATCHDOG_EXIT_GUARD_SECONDS,
    WATCHDOG_SILENCE_SECONDS,
    keep_watchdog_alive,
    lsp_command,
    read_frame,
    send_frame,
    wait_for_condition,
    wait_for_pid,
)
from tests.desktop.language_servers.process_probe import CLEANUP_CI_BUFFER_SECONDS, assert_all_gone

_FAST_CLEANUP_BUDGET_SECONDS: float = 1.0
# The 0.8 s and 1.0 s margins preserve the original per-case allowances.
_GRACEFUL_CLEANUP_BUDGET_SECONDS: float = PROXY_SERVER_EXIT_SECONDS + OWNED_GROUP_TERM_GRACE_SECONDS + 0.8
_UNRESPONSIVE_CLEANUP_BUDGET_SECONDS: float = (
    PROXY_SHUTDOWN_ANSWER_SECONDS + PROXY_SERVER_EXIT_SECONDS + OWNED_GROUP_TERM_GRACE_SECONDS + 1.0
)

_INITIALIZE_FRAME: dict[str, object] = {
    "frame": "lsp",
    "message": {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"processId": 7}},
}


@pytest.mark.parametrize(
    argnames=("ending", "mode", "budget"),
    argvalues=[
        pytest.param("eof", "normal", _FAST_CLEANUP_BUDGET_SECONDS, id="eof-normal-1"),
        pytest.param(
            "eof", "ignore-shutdown", _UNRESPONSIVE_CLEANUP_BUDGET_SECONDS, id="eof-ignore-shutdown-4.2"
        ),
        pytest.param(
            "term",
            "ignore-shutdown,spawn-grandchild",
            _UNRESPONSIVE_CLEANUP_BUDGET_SECONDS,
            id="term-ignore-shutdown,spawn-grandchild-4.2",
        ),
        pytest.param(
            "hup", "spawn-grandchild", _GRACEFUL_CLEANUP_BUDGET_SECONDS, id="hup-spawn-grandchild-3.2"
        ),
        pytest.param(
            "silent",
            "flood,spawn-grandchild",
            WATCHDOG_CLEANUP_ALLOWANCE_SECONDS,
            id="silent-flood,spawn-grandchild-1.5",
        ),
        # Keep the exit-soon ID for CI history even though the fixture now exits on request.
        pytest.param(
            "leader",
            "exit-on-request,spawn-grandchild",
            _FAST_CLEANUP_BUDGET_SECONDS,
            id="leader-exit-soon,spawn-grandchild-1",
        ),
    ],
)
@pytest.mark.ci_excluded(reason="flaky")
async def test_a21_proxy_hover_local_errors_and_cleanup(
    proxy_args: list[str],
    fake_pid_dir: Path,
    ending: str,
    mode: str,
    budget: float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forward hover and own the group on every ending.

    07.a.3 §5.5.2, line 503: a slo/ notification is dropped.
    07.a.3 §5.5.2, line 506: EOF, SIGTERM and SIGHUP all send shutdown then exit.
    """
    monkeypatch.setenv(name="FAKE_LS_MODE", value=mode)
    if ending == "silent":
        await _assert_watchdog_ends_flooded_proxy(
            proxy_args=proxy_args, fake_pid_dir=fake_pid_dir, budget=budget
        )
        return
    async with lsp_command(args=proxy_args) as proxy:
        assert (await read_frame(process=proxy))["frame"] == "ready"
        pids: list[int] = [proxy.pid, await wait_for_pid(path=fake_pid_dir / "server.pid")]
        if "spawn-grandchild" in mode:
            pids.append(await wait_for_pid(path=fake_pid_dir / "grandchild.pid"))
        await send_frame(process=proxy, frame=_INITIALIZE_FRAME)
        assert (await read_frame(process=proxy))["message"]["result"]["capabilities"]["hoverProvider"]
        if ending == "hup":
            await send_frame(
                process=proxy,
                frame={"frame": "lsp", "message": {"jsonrpc": "2.0", "method": "slo/unknown"}},
            )
        for request_id, method, expected in [
            (2, "textDocument/hover", "Fake hover"),
            ("slo-main:unknown", "slo/unknown", -32601),
            (7, "slo/x", -32600),
        ]:
            await send_frame(
                process=proxy,
                frame={
                    "frame": "lsp",
                    "message": {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": method,
                        "params": {},
                    },
                },
            )
            response = (await read_frame(process=proxy))["message"]
            assert response["id"] == request_id
            assert (
                response["result"]["contents"]["value"] if request_id == 2 else response["error"]["code"]
            ) == expected
        cleanup_started_at: float = time.monotonic()
        if ending == "eof":
            assert proxy.stdin is not None
            proxy.stdin.close()
            await asyncio.wait_for(fut=proxy.stdin.wait_closed(), timeout=LSP_HANG_GUARD_SECONDS)
        elif ending in {"term", "hup"}:
            proxy.send_signal(signal=signal.SIGTERM if ending == "term" else signal.SIGHUP)
        elif ending == "leader":
            # Exit only after all responses were checked, even if the runner delayed them.
            await send_frame(
                process=proxy,
                frame={"frame": "lsp", "message": {"jsonrpc": "2.0", "method": "fixture/exit"}},
            )
        assert_all_gone(
            pids=pids, within_seconds=budget + CLEANUP_CI_BUFFER_SECONDS, started_at=cleanup_started_at
        )
        if ending == "leader":
            assert await read_frame(process=proxy) == {"frame": "failed", "code": "server_exited"}
        assert await asyncio.wait_for(fut=proxy.wait(), timeout=LSP_HANG_GUARD_SECONDS) == (
            1 if ending == "leader" else 0
        )
        methods = [json.loads(line) for line in (fake_pid_dir / "methods.jsonl").read_text().splitlines()]
        assert methods[0] == {"method": "initialize", "processId": proxy.pid}
        assert not any(item.get("method", "").startswith("slo/") for item in methods)
        if ending in {"eof", "term", "hup"}:
            assert methods[-2:] == [{"method": "shutdown"}, {"method": "exit"}]


async def _assert_watchdog_ends_flooded_proxy(
    *, proxy_args: list[str], fake_pid_dir: Path, budget: float
) -> None:
    """Stop the pings only after a live server group has started a pipe-blocking write.

    Args:
        proxy_args (list[str]): Arguments for the proxy subprocess.
        fake_pid_dir (Path): Directory where the fixture records its PIDs.
        budget (float): Cleanup budget after the watchdog silence interval, in seconds.
    """
    watchdog_args: list[str] = ["--watchdog-silence-seconds", str(WATCHDOG_SILENCE_SECONDS)]
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, mode="rb", buffering=0) as main_stdout,
        os.fdopen(write_fd, mode="wb") as proxy_stdout,
    ):
        async with lsp_command(args=[*proxy_args, *watchdog_args], stdout=proxy_stdout) as proxy:
            async with keep_watchdog_alive(process=proxy):
                ready: bytes = await asyncio.wait_for(
                    fut=asyncio.to_thread(main_stdout.readline), timeout=LSP_HANG_GUARD_SECONDS
                )
                assert json.loads(ready)["frame"] == "ready"
                pids: list[int] = [
                    proxy.pid,
                    await wait_for_pid(path=fake_pid_dir / "server.pid"),
                    await wait_for_pid(path=fake_pid_dir / "grandchild.pid"),
                ]
                await send_frame(process=proxy, frame=_INITIALIZE_FRAME)
                await wait_for_condition(
                    description="backpressure from unread proxy stdout",
                    predicate=lambda: _is_pipe_backed_up(pipe=proxy_stdout),
                )
                proxy_stdout.close()
            # Neither drain stdout nor close stdin: only silence should end this proxy.
            # Allow the silence interval before charging time to cleanup; never exceed the exit guard.
            assert_all_gone(
                pids=pids,
                within_seconds=min(
                    WATCHDOG_EXIT_GUARD_SECONDS, WATCHDOG_SILENCE_SECONDS + budget + CLEANUP_CI_BUFFER_SECONDS
                ),
                started_at=time.monotonic(),
            )
            assert await asyncio.wait_for(fut=proxy.wait(), timeout=LSP_HANG_GUARD_SECONDS) == 0


def _is_pipe_backed_up(*, pipe: BinaryIO) -> bool:
    """Check whether stdout has stopped accepting writes without consuming any output."""
    _, writable, _ = select.select([], [pipe], [], 0)  # Positional-only API.
    return not writable


async def test_a21_proxy_terminates_group_when_stdout_breaks(
    proxy_args: list[str], fake_pid_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """07.a.3 §5.5.2, line 505: BrokenPipeError on stdout → terminate, exit 0."""
    monkeypatch.setenv(name="FAKE_LS_MODE", value="spawn-grandchild")
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, mode="rb") as main_stdout, os.fdopen(write_fd, mode="wb") as proxy_stdout:
        async with lsp_command(args=proxy_args, stdout=proxy_stdout) as proxy:
            proxy_stdout.close()
            ready: bytes = await asyncio.wait_for(fut=asyncio.to_thread(main_stdout.readline), timeout=10)
            assert json.loads(ready)["frame"] == "ready"
            pids: list[int] = [
                await wait_for_pid(path=fake_pid_dir / "server.pid"),
                await wait_for_pid(path=fake_pid_dir / "grandchild.pid"),
            ]
            main_stdout.close()
            # Keep stdin open: only the server's next response hits the broken pipe.
            cleanup_started_at: float = time.monotonic()
            await send_frame(
                process=proxy,
                frame={"frame": "lsp", "message": {"jsonrpc": "2.0", "id": 1, "method": "initialize"}},
            )
            assert_all_gone(
                pids=[proxy.pid, *pids],
                within_seconds=_FAST_CLEANUP_BUDGET_SECONDS + CLEANUP_CI_BUFFER_SECONDS,
                started_at=cleanup_started_at,
            )
            assert await asyncio.wait_for(fut=proxy.wait(), timeout=LSP_HANG_GUARD_SECONDS) == 0


async def test_a21_proxy_retires_group_when_server_input_queue_fills(
    proxy_args: list[str], fake_pid_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """07.a.3 §5.5.2, line 496: full 16 MiB server input queue → failed{server_stalled}."""
    monkeypatch.setenv(name="FAKE_LS_MODE", value="stop-reading,spawn-grandchild")
    async with lsp_command(args=proxy_args) as proxy:
        assert (await read_frame(process=proxy))["frame"] == "ready"
        pids: list[int] = [
            await wait_for_pid(path=fake_pid_dir / "server.pid"),
            await wait_for_pid(path=fake_pid_dir / "grandchild.pid"),
        ]
        await send_frame(
            process=proxy,
            frame={"frame": "lsp", "message": {"jsonrpc": "2.0", "id": 1, "method": "initialize"}},
        )
        assert (await read_frame(process=proxy))["message"]["id"] == 1

        # Each line fits main's 2 MiB limit; only the ninth can overflow the server queue.
        notification: dict[str, object] = {
            "jsonrpc": "2.0",
            "method": "workspace/didChangeConfiguration",
            "params": {"settings": {"text": "x" * (2 * 1024 * 1024 - 1024)}},
        }
        for _ in range(8):
            await send_frame(process=proxy, frame={"frame": "lsp", "message": notification})
        await send_frame(
            process=proxy,
            frame={
                "frame": "lsp",
                "message": {"jsonrpc": "2.0", "id": "slo-main:probe", "method": "slo/unknown"},
            },
        )
        assert (await read_frame(process=proxy))["message"]["id"] == "slo-main:probe"
        cleanup_started_at: float = time.monotonic()
        await send_frame(process=proxy, frame={"frame": "lsp", "message": notification})
        assert_all_gone(
            pids=[proxy.pid, *pids],
            within_seconds=_FAST_CLEANUP_BUDGET_SECONDS + CLEANUP_CI_BUFFER_SECONDS,
            started_at=cleanup_started_at,
        )
        assert await read_frame(process=proxy) == {"frame": "failed", "code": "server_stalled"}
        assert await asyncio.wait_for(fut=proxy.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (b"", None)
        assert proxy.returncode == 1


async def test_a21_proxy_maps_registered_local_method_error(tmp_path: Path, fake_pid_dir: Path) -> None:
    """07.a.3 §5.5.2, line 503: a local DesktopRequestError → -32001 with data.code.

    Exercise the public proxy seam in a separate process: §3.5 leaves CLI registration to 07.a.4.
    """
    proxy_script: str = dedent("""
        import asyncio
        import sys
        from pathlib import Path

        from src.desktop.language_servers.catalog import LanguageServerCatalog
        from src.desktop.language_servers.proxy import LanguageServerProxy
        from src.desktop.protocol import MAX_FRAME_BYTES, DesktopRequestError
        from src.utils.json_line_stdio import FrameWriter, connect_stdin

        async def refuse(*, params: dict[str, object]) -> dict[str, object]:
            raise DesktopRequestError(code="invalid_request", message="Local method refused.")

        async def serve() -> int:
            proxy = LanguageServerProxy(
                worktree=Path(sys.argv[1]),
                language="python",
                catalog=LanguageServerCatalog.for_this_process(),
                watchdog_silence_seconds=45,
                local_methods={"slo/refuse": refuse},
            )
            return await proxy.serve(
                stdin=await connect_stdin(), writer=FrameWriter.for_process_stdout(max_line_bytes=MAX_FRAME_BYTES)
            )

        raise SystemExit(asyncio.run(serve()))
        """)
    request: dict[str, object] = {"jsonrpc": "2.0", "id": "slo-main:refused", "method": "slo/refuse"}
    proxy = await asyncio.to_thread(
        subprocess.run,
        args=[sys.executable, "-c", proxy_script, str(tmp_path)],
        input=json.dumps({"frame": "lsp", "message": request}) + "\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proxy.returncode == 0, proxy.stderr
    ready, response = [json.loads(line) for line in proxy.stdout.splitlines()]
    assert ready["frame"] == "ready"
    assert response == {
        "frame": "lsp",
        "message": {
            "jsonrpc": "2.0",
            "id": "slo-main:refused",
            "error": {
                "code": -32001,
                "message": "Local method refused.",
                "data": {"code": "invalid_request"},
            },
        },
    }
    assert '"slo/refuse"' not in (fake_pid_dir / "methods.jsonl").read_text(encoding="utf-8")


async def test_a24_proxy_reports_server_exited_when_spawn_fails(
    proxy_args: list[str], fake_pid_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """07.a.3 §5.5.1, line 489: spawn OSError → failed{server_exited}, before ready."""
    # Catalog lookup sees the fake from the CLI cwd. Spawn resolves relative
    # executable paths from the worktree instead, where this file doesn't exist.
    fixture_bin: Path = Path(__file__).with_name("bin")
    monkeypatch.setenv(name="PATH", value=os.path.relpath(path=fixture_bin))
    async with lsp_command(args=proxy_args) as proxy:
        assert await read_frame(process=proxy) == {"frame": "failed", "code": "server_exited"}
        assert await asyncio.wait_for(fut=proxy.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (b"", None)
        assert proxy.returncode == 1
        assert not (fake_pid_dir / "server.pid").exists()


async def test_a24_proxy_exits_73_when_lock_is_unavailable(
    proxy_args: list[str], fake_pid_dir: Path, language_server_home: Path
) -> None:
    """07.a.3 §5.5.1, line 485: an unavailable owner lock exits 73 without launching."""
    (language_server_home / "run").mkdir(exist_ok=True)
    (language_server_home / "run" / "lsp-proxy").touch()
    async with lsp_command(args=proxy_args) as proxy:
        assert await asyncio.wait_for(fut=proxy.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (b"", None)
        assert proxy.returncode == 73
        assert not (fake_pid_dir / "server.pid").exists()


async def test_a24_proxy_reports_server_exited_when_server_framing_is_invalid(
    proxy_args: list[str], fake_pid_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """07.a.3 §5.5.1 line 489 / §5.5.2 line 507: missing Content-Length → server_exited."""
    monkeypatch.setenv(name="FAKE_LS_MODE", value="bad-framing")
    async with lsp_command(args=proxy_args) as proxy:
        assert (await read_frame(process=proxy))["frame"] == "ready"
        server_pid: int = await wait_for_pid(path=fake_pid_dir / "server.pid")
        cleanup_started_at: float = time.monotonic()
        await send_frame(
            process=proxy,
            frame={"frame": "lsp", "message": {"jsonrpc": "2.0", "id": 1, "method": "initialize"}},
        )
        assert_all_gone(
            pids=[proxy.pid, server_pid],
            within_seconds=_FAST_CLEANUP_BUDGET_SECONDS + CLEANUP_CI_BUFFER_SECONDS,
            started_at=cleanup_started_at,
        )
        assert await read_frame(process=proxy) == {"frame": "failed", "code": "server_exited"}
        assert await asyncio.wait_for(fut=proxy.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (b"", None)
        assert proxy.returncode == 1


@pytest.mark.parametrize(
    argnames="option,invalid_value", argvalues=[("--session", "not-a-uuid"), ("--language", "ruby")]
)
async def test_a24_proxy_refuses_invalid_cli_arguments(
    proxy_args: list[str], fake_pid_dir: Path, language_server_home: Path, option: str, invalid_value: str
) -> None:
    """07.a.3 §5.5.1, line 483: invalid --session or --language exits 2 before acquiring the lock."""
    proxy_args[proxy_args.index(option) + 1] = invalid_value
    async with lsp_command(args=proxy_args) as proxy:
        assert await asyncio.wait_for(fut=proxy.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (b"", None)
        assert proxy.returncode == 2
        assert not (language_server_home / "run" / "lsp-proxy").exists()
        assert not (fake_pid_dir / "server.pid").exists()


@pytest.mark.parametrize(
    "scenario",
    [
        "twin",
        "oversized-server",
        "unknown-session",
        "missing-worktree",
        "empty-path",
        "oversized-main",
        "non-json",
    ],
)
async def test_a24_proxy_refusals_and_oversized_messages(
    proxy_args: list[str],
    fake_pid_dir: Path,
    tmp_path: Path,
    scenario: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse a second owner and bound each side without losing RPC correlation.

    07.a.3 §5.5.1, line 484: an unavailable worktree returns failed{workspace_unavailable}, exit 1.
    07.a.3 §5.5.2, line 504: drop oversized server notifications; return -32603 for requests and responses.
    """
    startup_failure_codes: dict[str, str] = {
        "unknown-session": "session_not_found",
        "missing-worktree": "workspace_unavailable",
        "empty-path": "server_not_installed",
    }
    if scenario == "unknown-session":
        proxy_args[2] = str(uuid4())
    elif scenario == "missing-worktree":
        (tmp_path / "worktree").rmdir()
    elif scenario == "empty-path":
        monkeypatch.setenv("PATH", "")
    elif scenario == "oversized-server":
        monkeypatch.setenv(name="FAKE_LS_MODE", value="huge-response,huge-notification,ask-client")
    async with lsp_command(args=proxy_args) as proxy:
        first = await read_frame(process=proxy)
        if scenario in startup_failure_codes:
            assert first == {"frame": "failed", "code": startup_failure_codes[scenario]}
            assert await asyncio.wait_for(fut=proxy.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (
                b"",
                None,
            )
            assert proxy.returncode == 1
            assert not (fake_pid_dir / "server.pid").exists()
            return
        assert first["frame"] == "ready"
        assert proxy.stdin is not None
        if scenario == "twin":
            pid_file = fake_pid_dir / "server.pid"
            original = await wait_for_pid(path=pid_file)
            async with lsp_command(args=proxy_args) as twin:
                assert await asyncio.wait_for(fut=twin.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (
                    b"",
                    None,
                )
                assert twin.returncode == 75
            assert int(pid_file.read_text()) == original
        elif scenario in {"oversized-main", "non-json"}:
            proxy.stdin.write(b"x" * (3 * 1024 * 1024 if scenario == "oversized-main" else 1) + b"\n")
            await asyncio.wait_for(fut=proxy.stdin.drain(), timeout=LSP_HANG_GUARD_SECONDS)
            assert await read_frame(process=proxy) == {"frame": "failed", "code": "protocol_error"}
            assert await asyncio.wait_for(fut=proxy.wait(), timeout=LSP_HANG_GUARD_SECONDS) == 1
            return
        else:
            for request_id, method in [(1, "initialize"), (2, "textDocument/hover")]:
                await send_frame(
                    process=proxy,
                    frame={
                        "frame": "lsp",
                        "message": {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "method": method,
                            "params": {},
                        },
                    },
                )
                result = (await read_frame(process=proxy))["message"]
                assert result["id"] == request_id
                if method == "textDocument/hover":
                    assert result["error"]["code"] == -32603
        proxy.stdin.close()
        assert await asyncio.wait_for(fut=proxy.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (b"", None)
        assert proxy.returncode == 0
        if scenario == "oversized-server":
            methods = [json.loads(line) for line in (fake_pid_dir / "methods.jsonl").read_text().splitlines()]
            assert any(
                item.get("id") == "fake:ask-client" and item["error"]["code"] == -32603 for item in methods
            )
