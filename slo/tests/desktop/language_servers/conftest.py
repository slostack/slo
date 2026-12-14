"""Per-test directories for language-server state and display paths."""

import asyncio
import json
import os
import shutil
import signal
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import MAX_FRAME_BYTES
from tests.desktop.conftest import register_session_metadata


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
    for pid_file in (directory / "grandchild.pid", directory / "server.pid", directory / "step.pid"):
        if pid_file.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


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
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await asyncio.wait_for(process.communicate(), timeout=5)


async def read_frame(*, process: asyncio.subprocess.Process, timeout: float = 10) -> dict[str, Any]:
    """Require a frame within the deadline rather than accepting silent CLI exit."""
    assert process.stdout is not None
    line = await asyncio.wait_for(process.stdout.readline(), timeout=timeout)
    assert line, f"Expected a protocol frame (CLI exit: {process.returncode})"
    return json.loads(line)


async def send_frame(*, process: asyncio.subprocess.Process, frame: dict[str, Any]) -> None:
    """Send one JSON line while leaving the owner stdin open."""
    assert process.stdin is not None
    process.stdin.write(json.dumps(frame).encode() + b"\n")
    await asyncio.wait_for(process.stdin.drain(), timeout=5)


async def wait_for_pid(*, path: Path) -> int:
    """Wait for the fake to publish its PID after setting its signal behavior."""
    async with asyncio.timeout(6):
        while not path.exists():
            await asyncio.sleep(0.01)
    return int(path.read_text())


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
