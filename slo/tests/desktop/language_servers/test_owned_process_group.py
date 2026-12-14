"""Exercise ownership and cleanup against real processes and process groups."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import pytest

from src.desktop.instance_lock import DesktopHelperAlreadyRunningError, DesktopHelperInstanceLock
from src.desktop.language_servers.locks import install_lock_path, proxy_lock_path
from src.desktop.language_servers.owned_process_group import OwnedProcessGroup
from src.desktop.language_servers.silence_watchdog import SilenceWatchdog
from tests.desktop.language_servers.process_probe import assert_all_gone

_FIXTURE_BIN = Path(__file__).resolve().parent / "bin"
_PARENT_DEATH_EXEC = [sys.executable, "-I", "-m", "src.desktop.language_servers.parent_death_exec"]


def _server_environment(*, pid_dir: Path, mode: str) -> dict[str, str]:
    """Put the fixture on PATH and give it a test-local directory for its PID files."""
    return {
        **os.environ,
        "PATH": os.pathsep.join((str(_FIXTURE_BIN), str(Path(sys.executable).parent), os.environ["PATH"])),
        "FAKE_LS_MODE": mode,
        "FAKE_LS_PID_DIR": str(pid_dir),
    }


async def _read_pid(*, pid_file: Path) -> int:
    """Read the PID published when the fixture is ready for signals."""
    deadline = time.monotonic() + 3
    while not pid_file.exists():
        assert time.monotonic() < deadline, f"No PID published at {pid_file}"
        await asyncio.sleep(0.01)
    return int(pid_file.read_text(encoding="ascii"))


@asynccontextmanager
async def _group_with_grandchild(
    *, pid_dir: Path
) -> AsyncIterator[tuple[OwnedProcessGroup, tuple[int, int]]]:
    """Start a real group and force cleanup even if an acceptance assertion fails."""
    owned_process_group = await OwnedProcessGroup.spawn(
        argv=["basedpyright-langserver", "--stdio"],
        cwd=pid_dir,
        environment=_server_environment(pid_dir=pid_dir, mode="spawn-grandchild"),
        with_stdin=True,
        merge_stderr=False,
    )
    try:
        leader_pid = await _read_pid(pid_file=pid_dir / "server.pid")
        grandchild_pid = await _read_pid(pid_file=pid_dir / "grandchild.pid")
        assert os.getpgid(leader_pid) == os.getpgid(grandchild_pid) == leader_pid
        yield owned_process_group, (leader_pid, grandchild_pid)
    finally:
        # Use the real group directly so a regression in either cleanup method cannot leak it.
        pid_file = pid_dir / "server.pid"
        if pid_file.exists():
            with suppress(ProcessLookupError):
                os.killpg(int(pid_file.read_text(encoding="ascii")), signal.SIGKILL)
        else:
            owned_process_group.kill_group_now()
        await asyncio.wait_for(owned_process_group.wait_leader(), timeout=3)
        await asyncio.wait_for(owned_process_group.leader_output.read(), timeout=3)


@pytest.mark.parametrize("ending", ["terminate-twice", "leader-exited", "watchdog", "missing-executable"])
async def test_a22_owned_process_group_cleans_up(*, tmp_path: Path, ending: str) -> None:
    """Reap descendants after TERM, early leader exit, or watchdog silence; reject missing argv."""
    if ending == "missing-executable":
        with pytest.raises(FileNotFoundError) as missing:
            unexpected_group = await OwnedProcessGroup.spawn(
                argv=["no-such-language-server"],
                cwd=tmp_path,
                environment={"PATH": str(tmp_path)},
                with_stdin=False,
                merge_stderr=True,
            )
            unexpected_group.kill_group_now()
            await asyncio.wait_for(unexpected_group.leader_output.read(), timeout=3)
        assert missing.value.filename == "no-such-language-server"
        return

    async with _group_with_grandchild(pid_dir=tmp_path) as (owned_process_group, pids):
        if ending == "watchdog":
            await _assert_watchdog_cleanup(owned_process_group=owned_process_group, pids=pids)
            return
        if ending == "leader-exited":
            assert owned_process_group.leader_input is not None
            owned_process_group.leader_input.close()
            assert await asyncio.wait_for(owned_process_group.wait_leader(), timeout=1) == 0
            await _assert_terminated(owned_process_group=owned_process_group, pids=pids, within_seconds=1)
            return

        await _assert_terminated(owned_process_group=owned_process_group, pids=pids, within_seconds=1.5)
        assert await owned_process_group.wait_leader() == -signal.SIGTERM
        await asyncio.wait_for(owned_process_group.terminate(grace_seconds=0.5), timeout=0.2)


async def _assert_terminated(
    *, owned_process_group: OwnedProcessGroup, pids: tuple[int, int], within_seconds: float
) -> None:
    """Require termination and disappearance of both processes within one shared budget."""
    deadline = time.monotonic() + within_seconds
    await asyncio.wait_for(owned_process_group.terminate(grace_seconds=0.5), timeout=within_seconds)
    assert_all_gone(pids=pids, within_seconds=max(0.0, deadline - time.monotonic()))


async def _assert_watchdog_cleanup(*, owned_process_group: OwnedProcessGroup, pids: tuple[int, int]) -> None:
    """Reset the real watchdog past one silence period, then let it kill from its own thread."""
    silence_thread_ids: list[int] = []

    def on_silence() -> None:
        """Kill the group from the watchdog thread, independently of the event loop."""
        silence_thread_ids.append(threading.get_ident())
        owned_process_group.kill_group_now()

    watchdog = SilenceWatchdog(silence_seconds=0.2, on_silence=on_silence, check_interval_seconds=0.01)
    watchdog.start()
    for _ in range(10):
        watchdog.frame_received()
        await asyncio.sleep(0.03)
        assert not silence_thread_ids, "watchdog fired while frames were arriving"
        assert os.getpgid(pids[1]) == os.getpgid(pids[0]) == pids[0]
    assert_all_gone(pids=pids, within_seconds=1.5)
    assert len(silence_thread_ids) == 1
    assert silence_thread_ids[0] != threading.get_ident()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PR_SET_PDEATHSIG")
@pytest.mark.parametrize("parent_matches", [True, False], ids=["owner-killed", "wrong-parent"])
async def test_a28_linux_parent_death_exec(*, tmp_path: Path, parent_matches: bool) -> None:
    """Reject a stale parent PID before exec, or die if the verified parent is killed."""
    parent_pid_arg = '"$$"' if parent_matches else '"1"'
    owner = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        f'"$@" --parent-pid {parent_pid_arg} -- "$(command -v basedpyright-langserver)" & wait "$!"',
        "sh",
        *_PARENT_DEATH_EXEC,
        cwd=tmp_path,
        env=_server_environment(pid_dir=tmp_path, mode="ignore-eof" if parent_matches else "normal"),
        stdin=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    pid_file = tmp_path / "server.pid"
    try:
        if not parent_matches:
            assert await asyncio.wait_for(owner.wait(), timeout=3) == 1
            assert not pid_file.exists()
            return

        server_pid = await _read_pid(pid_file=pid_file)
        assert os.getpgid(server_pid) == owner.pid
        owner.kill()
        assert_all_gone(pids=[server_pid], within_seconds=1)
        assert await owner.wait() == -signal.SIGKILL
    finally:
        with suppress(ProcessLookupError):
            os.killpg(owner.pid, signal.SIGKILL)
        await owner.wait()


def test_language_server_lock_paths_use_distinct_instance_locks(tmp_path: Path) -> None:
    """Proxy keys are worktree/language-specific and installer keys are server-specific."""
    worktree = Path("/worktree")
    proxy_path = proxy_lock_path(slo_home=tmp_path, worktree=worktree, language="python")
    install_path = install_lock_path(slo_home=tmp_path, server_id="basedpyright")
    assert proxy_path == tmp_path / "run/lsp-proxy/377a7387ec583a92eff3d0431822399a.lock"
    assert install_path == tmp_path / "run/lsp-install/basedpyright.lock"
    assert proxy_path != proxy_lock_path(slo_home=tmp_path, worktree=worktree, language="go")
    assert proxy_path != proxy_lock_path(slo_home=tmp_path, worktree=worktree / "other", language="python")
    with (
        DesktopHelperInstanceLock.acquire(lock_path=proxy_path),
        DesktopHelperInstanceLock.acquire(lock_path=install_path),
    ):
        with pytest.raises(DesktopHelperAlreadyRunningError):
            DesktopHelperInstanceLock.acquire(lock_path=proxy_path)
        with pytest.raises(DesktopHelperAlreadyRunningError):
            DesktopHelperInstanceLock.acquire(lock_path=install_path)
