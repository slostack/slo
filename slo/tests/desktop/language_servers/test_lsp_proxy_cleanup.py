"""The real proxy's lock and leader lifetime after uncatchable owner death."""

import asyncio
import sys
from pathlib import Path

import pytest

from tests.desktop.language_servers.conftest import lsp_command, read_frame, wait_for_pid
from tests.desktop.language_servers.process_probe import assert_all_gone


@pytest.mark.parametrize(
    "platform",
    [
        pytest.param(
            "linux", marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")
        ),
        pytest.param(
            "darwin",
            marks=[
                pytest.mark.skipif(sys.platform != "darwin", reason="macOS stdin EOF"),
                pytest.mark.ci_excluded(reason="needs a host CI does not have"),
            ],
        ),
    ],
)
async def test_a28_proxy_sigkill_frees_lock_and_ends_leader(
    proxy_args: list[str],
    fake_pid_dir: Path,
    platform: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux kills even an EOF-ignoring leader; macOS closes the server's input pipe."""
    monkeypatch.setenv("FAKE_LS_MODE", "ignore-eof" if platform == "linux" else "normal")
    async with lsp_command(args=proxy_args) as owner:
        assert (await read_frame(process=owner))["frame"] == "ready"
        leader = await wait_for_pid(path=fake_pid_dir / "server.pid")
        owner.kill()
        assert_all_gone(pids=[leader], within_seconds=1 if platform == "linux" else 2)
        assert await asyncio.wait_for(owner.wait(), timeout=2) == -9
    monkeypatch.setenv("FAKE_LS_MODE", "normal")
    async with lsp_command(args=proxy_args) as replacement:
        assert (await read_frame(process=replacement))["frame"] == "ready"
        assert replacement.stdin is not None
        replacement.stdin.close()
        assert await asyncio.wait_for(replacement.communicate(), timeout=5) == (b"", None)
        assert replacement.returncode == 0
