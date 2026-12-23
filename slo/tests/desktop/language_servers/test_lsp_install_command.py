"""Real install CLI cancellation, parent death, progress, and leftover cleanup."""

import asyncio
import json
import signal
import sys
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

import pytest

from src.desktop.language_servers.owned_process_group import OWNED_GROUP_TERM_GRACE_SECONDS
from src.desktop.language_servers.step_runner import bounded_install_line
from tests.desktop.language_servers.conftest import (
    LSP_HANG_GUARD_SECONDS,
    WATCHDOG_CLEANUP_ALLOWANCE_SECONDS,
    WATCHDOG_SILENCE_SECONDS,
    keep_watchdog_alive,
    lsp_command,
    read_frame,
    wait_for_pid,
)
from tests.desktop.language_servers.process_probe import CLEANUP_CI_BUFFER_SECONDS, assert_all_gone

_ARGS = ["lsp-install", "--server", "gopls"]
_INSTALL_CLEANUP_BUDGET_SECONDS: float = OWNED_GROUP_TERM_GRACE_SECONDS + 1.0
_SUCCESS = {"frame": "finished", "outcome": "succeeded", "message": None, "code": None}


@pytest.mark.parametrize(
    argnames="command,removed_value,unknown_value",
    argvalues=[("lsp-install", "vtsls", "unknown-server"), ("lsp-proxy", "typescript", "unknown-language")],
)
async def test_removed_language_server_is_refused_like_unknown_value(
    command: str,
    removed_value: str,
    unknown_value: str,
    proxy_args: list[str],
    fake_pid_dir: Path,
    isolated_slo_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """07.a.3 §4.1 line 305: removed inputs get the same CLI refusal as unknown inputs."""
    monkeypatch.setenv(name="PATH", value="")  # Never run a real install recipe.
    args: list[str] = _ARGS[:-1] if command == "lsp-install" else proxy_args[:-1]
    option: str = "--server" if command == "lsp-install" else "--language"
    refusals: list[tuple[int | None, bytes, list[str]]] = []
    for value in (unknown_value, removed_value):
        async with lsp_command(args=[*args, value], stderr=asyncio.subprocess.PIPE) as process:
            stdout, stderr = await asyncio.wait_for(fut=process.communicate(), timeout=LSP_HANG_GUARD_SECONDS)
        message: str = stderr.decode(encoding="utf-8")
        assert f"Invalid value for '{option}': '{value}' is not one of" in message, value
        usage: list[str] = [line for line in message.splitlines() if line.startswith(("Usage:", "Try "))]
        refusals.append((process.returncode, stdout, usage))
        assert not (isolated_slo_home / "run" / command).exists()
        assert not list(fake_pid_dir.iterdir())
    assert refusals[0] == refusals[1]
    assert refusals[0][:2] == (2, b"") and len(refusals[0][2]) == 2


@pytest.mark.parametrize(argnames="ending", argvalues=["twin", "silent", "term", "hup", "eof"])
async def test_a26_install_busy_silent_and_signalled(
    ending: str,
    fake_pid_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_slo_home: Path,
    record_property: Callable[[str, float], None],
) -> None:
    """07.a.3 §5.5.3 lines 504–512: EOF and both stop signals cancel without a finished frame."""
    monkeypatch.setenv(name="FAKE_STEP_MODE", value="ignore-term-with-grandchild")
    watchdog = ["--watchdog-silence-seconds", str(WATCHDOG_SILENCE_SECONDS)] if ending == "silent" else []
    async with lsp_command(args=[*_ARGS, *watchdog]) as owner:
        # Start the silence scenario only once the real step and grandchild are running.
        async with keep_watchdog_alive(process=owner) if ending == "silent" else nullcontext():
            assert (await read_frame(process=owner))["frame"] == "progress"
            assert await read_frame(process=owner) == {
                "frame": "progress",
                "line": "Waiting for cancellation",
            }
            pids: list[int] = [
                await wait_for_pid(path=fake_pid_dir / name) for name in ("step.pid", "grandchild.pid")
            ]
        if ending == "silent":
            silence_started_at: float = time.monotonic()
            # Wait for actual exit with stdin still open.
            assert_all_gone(
                pids=[owner.pid, *pids],
                within_seconds=WATCHDOG_SILENCE_SECONDS
                + WATCHDOG_CLEANUP_ALLOWANCE_SECONDS
                + CLEANUP_CI_BUFFER_SECONDS,
                started_at=silence_started_at,
            )
            record_property("silent_cleanup_seconds", time.monotonic() - silence_started_at)
        else:
            if ending == "twin":
                async with lsp_command(args=_ARGS) as twin:
                    assert await asyncio.wait_for(fut=twin.communicate(), timeout=LSP_HANG_GUARD_SECONDS) == (
                        b"",
                        None,
                    )
                    assert twin.returncode == 75
                assert int((fake_pid_dir / "step.pid").read_text()) == pids[0]
            cleanup_started_at: float = time.monotonic()
            if ending == "eof":
                assert owner.stdin is not None
                owner.stdin.close()
                await asyncio.wait_for(fut=owner.stdin.wait_closed(), timeout=LSP_HANG_GUARD_SECONDS)
            else:
                owner.send_signal(signal=signal.SIGHUP if ending == "hup" else signal.SIGTERM)
            assert_all_gone(
                pids=[owner.pid, *pids],
                within_seconds=_INSTALL_CLEANUP_BUDGET_SECONDS + CLEANUP_CI_BUFFER_SECONDS,
                started_at=cleanup_started_at,
            )
        output, _ = await asyncio.wait_for(fut=owner.communicate(), timeout=LSP_HANG_GUARD_SECONDS)
        assert all(json.loads(line)["frame"] == "progress" for line in output.splitlines())
        assert owner.returncode == 1
        if ending != "silent":
            assert not (isolated_slo_home / "language-servers/gopls").exists()


@pytest.mark.parametrize(
    "platform",
    [
        pytest.param(
            "linux", marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")
        ),
        pytest.param(
            "darwin",
            marks=[
                pytest.mark.skipif(sys.platform != "darwin", reason="macOS closed output pipe"),
                pytest.mark.ci_excluded(reason="needs a host CI does not have"),
            ],
        ),
    ],
)
async def test_a29_install_sigkill_leaves_no_manifest_and_next_install_succeeds(
    fake_pid_dir: Path,
    isolated_slo_home: Path,
    platform: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = isolated_slo_home / "language-servers/gopls/install.json"
    monkeypatch.setenv("FAKE_STEP_MODE", "sleep-with-output")
    async with lsp_command(args=_ARGS) as owner:
        assert (await read_frame(process=owner))["frame"] == "progress"
        assert await read_frame(process=owner) == {"frame": "progress", "line": "Still installing"}
        leader = await wait_for_pid(path=fake_pid_dir / "step.pid")
        owner.kill()
        assert_all_gone(pids=[leader], within_seconds=1 if platform == "linux" else 2)
        assert await asyncio.wait_for(owner.wait(), timeout=2) == -9
        assert not manifest.exists()
    monkeypatch.setenv("FAKE_STEP_MODE", "succeed")
    async with lsp_command(args=_ARGS) as replacement:
        assert (await read_frame(process=replacement))["frame"] == "progress"
        assert await read_frame(process=replacement) == _SUCCESS
        assert await asyncio.wait_for(replacement.wait(), timeout=2) == 0
    assert json.loads(manifest.read_text())["version"] == "v0.24.0"


async def test_a42_install_progress_is_ordered_live_and_bounded(
    fake_pid_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """07.a.3 §4.5 line 338 and A42 line 732: ordered progress fits the inclusive cap."""
    monkeypatch.setenv(name="FAKE_STEP_MODE", value="progress-both-streams")
    async with lsp_command(args=_ARGS) as owner:
        assert await read_frame(process=owner) == {
            "frame": "progress",
            "line": "$ GOBIN=~/language-servers/gopls/bin go install golang.org/x/tools/gopls@v0.24.0",
        }
        received = []
        for _ in range(5):
            received.append((await read_frame(process=owner), time.monotonic()))
        sent = [json.loads(line) for line in (fake_pid_dir / "sent.jsonl").read_text().splitlines()]
        assert {4096, 10_000} <= {len(record["line"]) for record in sent}
        for (frame, at), record in zip(received, sent, strict=True):
            line: str = record["line"]
            assert len(frame["line"]) <= 4096
            assert frame == {"frame": "progress", "line": line if len(line) <= 4096 else line[:4095] + "…"}
            assert record["at"] <= at < record["at"] + 1
        assert await read_frame(process=owner) == _SUCCESS
        assert await asyncio.wait_for(owner.communicate(), timeout=2) == (b"", None)
        assert owner.returncode == 0


@pytest.mark.parametrize(argnames="length", argvalues=[4095, 4096, 4097, 10_000])
def test_a42_bounded_install_line_includes_marker_in_command_echo_cap(length: int) -> None:
    """07.a.3 §4.5 line 338: the command echo has the same cap as step output."""
    line: str = "$ " + "x" * (length - 2)
    bounded: str = bounded_install_line(line=line)
    assert len(bounded) == min(length, 4096)
    assert bounded == (line if length <= 4096 else line[:4095] + "…")


async def test_a43_install_success_does_not_wait_for_inherited_output_pipe(
    fake_pid_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_STEP_MODE", "leader-exits-leaving-grandchild")
    async with lsp_command(args=_ARGS) as owner:
        assert (await read_frame(process=owner))["frame"] == "progress"
        grandchild = await wait_for_pid(path=fake_pid_dir / "grandchild.pid")
        assert await read_frame(process=owner, timeout=3.5) == _SUCCESS
        assert time.monotonic() - float((fake_pid_dir / "leader-exiting").read_text()) <= 3.5
        assert_all_gone(pids=[grandchild], within_seconds=0.2)
        assert await asyncio.wait_for(owner.wait(), timeout=2) == 0
