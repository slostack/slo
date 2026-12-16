"""Per-test directories for language-server state and display paths."""

import asyncio
import json
import os
import shutil
import signal
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import MAX_FRAME_BYTES
from tests.desktop.conftest import register_session_metadata
from tests.desktop.language_servers.process_probe import assert_all_gone

LSP_HANG_GUARD_SECONDS: float = 30.0
LSP_TEARDOWN_EOF_GUARD_SECONDS: float = 15.0
WATCHDOG_SILENCE_SECONDS: float = 3.0
WATCHDOG_CLEANUP_ALLOWANCE_SECONDS: float = 1.5
WATCHDOG_EXIT_GUARD_SECONDS: float = 12.0


@pytest.fixture(autouse=True)
def language_server_home(isolated_slo_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use the isolated SLO_HOME as HOME so display paths can be abbreviated."""
    monkeypatch.setenv("HOME", str(isolated_slo_home))
    return isolated_slo_home


@pytest.fixture
async def proxy_args(tmp_path: Path, fake_pid_dir: Path) -> list[str]:
    """Register a real session and name it rather than passing the worktree to the CLI."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    session_id = str(uuid4())
    await register_session_metadata(
        history_store=FilesystemSessionHistoryStore(),
        session_id=session_id,
        workdir=worktree,
    )
    return ["lsp-proxy", "--session", session_id, "--language", "python"]


@pytest.fixture
def fake_pid_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Put the executable fixtures first and collect real process IDs per test."""
    directory = tmp_path / "pids"
    directory.mkdir()
    fixture_bin = Path(__file__).with_name("bin")
    monkeypatch.setenv("PATH", f"{fixture_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LS_PID_DIR", str(directory))
    monkeypatch.setenv("FAKE_STEP_PID_DIR", str(directory))
    yield directory
    group_ids: list[int] = [int(path.read_text()) for path in directory.glob("*.pgid")]
    for group_id in group_ids:
        with suppress(ProcessLookupError):
            os.killpg(group_id, signal.SIGKILL)
    pids: list[int] = [int(path.read_text()) for path in directory.glob("*.pid")]
    # Also stop recorded processes whose group marker was not published.
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    assert_all_gone(pids=pids, within_seconds=LSP_HANG_GUARD_SECONDS)


@asynccontextmanager
async def lsp_command(
    *,
    args: list[str],
    stdout: int | BinaryIO = asyncio.subprocess.PIPE,
    stderr: int | None = None,
) -> AsyncIterator[asyncio.subprocess.Process]:
    """Start a real CLI with piped stdin, an optional stdout sink and optionally piped stderr."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "src.cli",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=stdout,
        stderr=stderr,
        limit=MAX_FRAME_BYTES,
        start_new_session=True,
    )
    try:
        yield process
    finally:
        assert process.stdin is not None
        process.stdin.close()
        try:
            await asyncio.wait_for(fut=process.communicate(), timeout=LSP_TEARDOWN_EOF_GUARD_SECONDS)
        except TimeoutError:
            # A blocked owner may not see EOF. The fake_pid_dir fixture reaps the
            # independently owned server/step groups after this CLI group exits.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await asyncio.wait_for(fut=process.communicate(), timeout=LSP_HANG_GUARD_SECONDS)


async def read_frame(
    *, process: asyncio.subprocess.Process, timeout: float = LSP_HANG_GUARD_SECONDS
) -> dict[str, Any]:
    """Require a frame within the deadline rather than accepting silent CLI exit."""
    assert process.stdout is not None
    line: bytes = await asyncio.wait_for(fut=process.stdout.readline(), timeout=timeout)
    assert line, f"Expected a protocol frame (CLI exit: {process.returncode})"
    return json.loads(line)


async def send_frame(*, process: asyncio.subprocess.Process, frame: dict[str, Any]) -> None:
    """Send one JSON line while leaving the owner stdin open."""
    assert process.stdin is not None
    process.stdin.write(json.dumps(frame).encode() + b"\n")
    # In Python 3.11 wait_for can swallow ping cancellation when drain completes.
    async with asyncio.timeout(delay=LSP_HANG_GUARD_SECONDS):
        await process.stdin.drain()


@asynccontextmanager
async def keep_watchdog_alive(*, process: asyncio.subprocess.Process) -> AsyncIterator[None]:
    """Feed the short test watchdog until the caller finishes setting up the silence scenario."""

    async def send_pings() -> None:
        """Send heartbeats during setup until cancelled or the command closes stdin."""
        while True:
            try:
                await send_frame(process=process, frame={"frame": "ping"})
            except ConnectionError:  # Includes BrokenPipeError if the command exits early.
                return
            await asyncio.sleep(delay=0.1)

    pings: asyncio.Task[None] = asyncio.create_task(coro=send_pings())
    try:
        yield
    finally:
        pings.cancel()
        try:
            await pings
        except asyncio.CancelledError:
            current_task: asyncio.Task[Any] | None = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                raise


async def wait_for_pid(*, path: Path) -> int:
    """Wait for the fake to publish its PID after setting its signal behavior."""
    await wait_for_condition(description=f"PID file {path}", predicate=path.is_file)
    return int(path.read_text())


async def wait_for_condition(*, description: str, predicate: Callable[[], bool]) -> None:
    """Poll for a test fixture event, returning as soon as its condition holds."""
    try:
        async with asyncio.timeout(delay=LSP_HANG_GUARD_SECONDS):
            while not predicate():
                await asyncio.sleep(delay=0.01)
    except TimeoutError as error:
        raise AssertionError(f"Timed out waiting for {description}") from error


def make_python_base(*, base: Path) -> Path:
    """Lay out a Python base without invoking an interpreter."""
    executable: Path = base / "bin/python3.12"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 99\n")
    executable.chmod(0o755)
    library: Path = base / "lib/python3.12"
    library.mkdir(parents=True)
    (library / "os.py").write_bytes(b"# standard library\n")
    return executable


def make_venv(*, venv: Path, interpreter: Path) -> Path:
    """Create a venv layout whose interpreter links to the supplied base."""
    (venv / "bin").mkdir(parents=True)
    (venv / "bin/python").symlink_to(interpreter)
    (venv / "pyvenv.cfg").write_text(f"home = {interpreter.parent}\nversion = 3.12.0\n")
    packages: Path = venv / "lib/python3.12/site-packages"
    packages.mkdir(parents=True)
    return packages.resolve()


@pytest.fixture
def go_toolchain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """Install the existing fake go in a real toolchain layout with a probe log."""
    goroot: Path = tmp_path / "go-sdk"
    (goroot / "src/runtime").mkdir(parents=True)
    (goroot / "bin").mkdir()
    executable: Path = goroot / "bin/go"
    shutil.copy2(Path(__file__).with_name("bin") / "go", executable)
    shutil.copy2(Path(__file__).with_name("fake_install_step.py"), goroot / "fake_install_step.py")
    modules: Path = tmp_path / "go/pkg/mod"
    modules.mkdir(parents=True)
    observed: Path = tmp_path / "go-observed.jsonl"
    monkeypatch.setenv(name="FAKE_GO_OBSERVED", value=str(observed))
    monkeypatch.setenv(name="GOROOT", value=str(goroot))
    monkeypatch.setenv(name="GOMODCACHE", value=str(modules))
    return goroot.resolve(), modules.resolve(), observed


def go_search_path(*, goroot: Path) -> str:
    """Put the fake first and give its shell launcher a real Python runner."""
    return os.pathsep.join((str(goroot / "bin"), str(Path(sys.executable).parent)))
