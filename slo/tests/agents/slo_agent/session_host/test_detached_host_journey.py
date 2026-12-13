"""Verify the detached launch-directory contract against real Slo subprocesses."""

import asyncio
import json
import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import TextIO
from uuid import uuid4

from tests.desktop.conftest import JsonFrame, SLO_ROOT, desktop_helper_process

WAIT_SECONDS: float = 30


def start_detached_host(*, launch_dir: Path, workdir: Path, resume_session_id: str | None = None) -> None:
    """Write the launch layout and start the real session host in a new OS session."""
    launch_dir.mkdir(parents=True)
    fifo: Path = launch_dir / "stdin"
    os.mkfifo(fifo)
    frames: Path = launch_dir / "frames"
    frames.touch()
    slo: Path = launch_dir.parent / "slo"
    slo.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m src.cli "$@"\n')
    slo.chmod(0o700)
    resume: str = "" if resume_session_id is None else f" --resume '{resume_session_id}'"
    run: Path = launch_dir / "run"
    run.write_text(
        f"echo $$ > '{launch_dir / 'pid'}'\n"
        f"exec '{slo}' session-host --workdir '{workdir}'{resume} 0<> '{fifo}' >> '{frames}'\n"
    )
    with (launch_dir / "stderr").open("wb") as stderr:
        child: subprocess.Popen[bytes] = subprocess.Popen(
            args=["/bin/sh", str(run)],
            cwd=SLO_ROOT,
            env={**os.environ, "PYTHONPATH": str(SLO_ROOT)},
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
    # The launch helper returns no process handle; reap its child without tying it to a reader.
    asyncio.get_running_loop().run_in_executor(None, child.wait)


async def _read_frame(*, reader: TextIO) -> JsonFrame:
    """Read the next complete frame while its writer is still running."""
    async with asyncio.timeout(WAIT_SECONDS):
        while True:
            position: int = reader.tell()
            line: str = reader.readline()
            if line.endswith("\n"):
                frame: JsonFrame = json.loads(line)
                return frame
            reader.seek(position)
            await asyncio.sleep(0.02)


async def test_a_detached_host_survives_the_link(tmp_path: Path, isolated_slo_home: Path) -> None:
    """3·A10: after the ready reader closes, a fresh real helper can list and send."""
    launch_dir: Path = isolated_slo_home / "home/.slo/session-hosts" / str(uuid4())
    frames: Path = launch_dir / "frames"
    client_message_id: str = str(uuid4())
    start_detached_host(launch_dir=launch_dir, workdir=tmp_path)
    try:
        with frames.open() as reader:
            ready: JsonFrame = await _read_frame(reader=reader)
        assert ready["frame"] == "ready", ready
        session_id: str = ready["session_id"]
        async with desktop_helper_process(
            argv=[sys.executable, "-m", "src.cli", "desktop-helper"], stderr_path=tmp_path / "helper.stderr"
        ) as helper:
            listing: JsonFrame = await helper.request(operation="list_sessions")
            assert listing["outcome"] == "ok", listing
            sessions = listing["payload"]["sessions"]
            assert [(row["session_id"], row["availability"]) for row in sessions] == [(session_id, "live")]
            os.kill(int((launch_dir / "pid").read_text()), 0)
            assert [json.loads(line)["frame"] for line in frames.read_text().splitlines()] == ["ready"]
            receipt: JsonFrame = await helper.request(
                operation="send_prompt",
                payload={"session_id": session_id, "client_message_id": client_message_id, "text": "Hello"},
            )
            assert receipt["outcome"] == "ok", receipt
            assert receipt["payload"]["client_message_id"] == client_message_id
            assert receipt["payload"]["session_id"] == session_id

        try:
            fd: int = os.open(launch_dir / "stdin", os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            raise AssertionError("the detached host must still hold the FIFO open") from error
        try:
            os.write(fd, b'{"protocol_version":1,"frame":"shutdown"}\n')
        finally:
            os.close(fd)
        with frames.open() as reader:
            assert (await _read_frame(reader=reader))["frame"] == "ready"
            assert await _read_frame(reader=reader) == {
                "protocol_version": 1,
                "frame": "stopped",
                "reason": "shutdown_requested",
            }
    finally:
        pid_file: Path = launch_dir / "pid"
        if pid_file.exists() and '"stopped"' not in frames.read_text():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


async def test_stop_reaches_a_detached_host(tmp_path: Path, isolated_slo_home: Path) -> None:
    """4·A9: the run pid is the lease pid, and the real helper stops the detached host."""
    launch_dir: Path = Path.home() / ".slo/session-hosts" / str(uuid4())
    frames: Path = launch_dir / "frames"
    start_detached_host(launch_dir=launch_dir, workdir=tmp_path)
    try:
        with frames.open() as reader:
            ready: JsonFrame = await _read_frame(reader=reader)
            assert ready["frame"] == "ready", ready
            session_id: str = ready["session_id"]
            lease_path: Path = isolated_slo_home / "sessions/history" / session_id / "owner.json"
            lease: JsonFrame = json.loads(lease_path.read_text())
            assert int((launch_dir / "pid").read_text()) == lease["pid"]

            async with desktop_helper_process(
                argv=[sys.executable, "-m", "src.cli", "desktop-helper"],
                stderr_path=tmp_path / "helper.stderr",
            ) as helper:
                stopped: JsonFrame = await helper.request(
                    operation="session_host_shutdown", payload={"session_id": session_id}
                )
                assert stopped["outcome"] == "ok", stopped
                assert stopped["payload"] == {}
                assert await _read_frame(reader=reader) == {
                    "protocol_version": 1,
                    "frame": "stopped",
                    "reason": "shutdown_requested",
                }
                repeated: JsonFrame = await helper.request(
                    operation="session_host_shutdown", payload={"session_id": session_id}
                )
                assert repeated["error"]["code"] == "session_unavailable", repeated
    finally:
        pid_file: Path = launch_dir / "pid"
        if pid_file.exists() and '"stopped"' not in frames.read_text():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
