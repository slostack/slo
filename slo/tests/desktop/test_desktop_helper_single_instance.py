"""Single-instance rule for ``slo desktop-helper`` (113.a.2.11 §3 and §4).

At most one desktop helper runs per OS user per machine. The journey tests start real
``slo desktop-helper`` subprocesses against the per-test SLO_HOME, so the lock file, the
exit codes and the pipes are the real ones. The lock class tests take a real ``flock`` on
a real file under ``tmp_path``. No store, session or lock is patched.
"""

from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.desktop.instance_lock import (
    DesktopHelperAlreadyRunningError,
    DesktopHelperInstanceLock,
    DesktopHelperLockUnavailableError,
)
from tests.desktop.conftest import (
    HELPER_ARGV,
    SLO_ROOT,
    DesktopHelperProcess,
    JsonFrame,
    desktop_helper_process,
)

SUBPROCESS_TIMEOUT_SECONDS: float = 30.0
"""Upper bound for one helper process; a helper that is not refused exits at once on closed stdin."""

REFUSED_EXIT_CODE: int = 75
"""Exit code of a helper refused because another desktop helper holds the lock (113.a.2.11 §3)."""

LOCK_UNAVAILABLE_EXIT_CODE: int = 73
"""Exit code of a helper that could not create or lock the lock file, so it started nothing."""

LINGERING_HELPER_SOURCE: str = """
import sys
import threading
import time
from pathlib import Path

from src.cli.app import app

signals = Path(sys.argv[1])


def linger() -> None:
    while not (signals / "let-go").exists():
        time.sleep(0.05)


threading.Thread(target=linger).start()
try:
    app(args=["desktop-helper"])
except SystemExit:
    (signals / "served").touch()
    raise
"""
"""A real ``slo desktop-helper`` whose process outlives its serve loop.

A non-daemon thread keeps the interpreter alive after the helper returned, the way an unjoined
worker thread would. The process touches ``served`` when the helper has returned and ends once
``let-go`` exists."""

HOLDER_WITH_CHILD_SOURCE: str = """
import subprocess
import sys
from pathlib import Path

from src.desktop.instance_lock import DesktopHelperInstanceLock

DesktopHelperInstanceLock.acquire(lock_path=Path(sys.argv[1]))
child = subprocess.Popen(args=["sleep", "60"], stdout=subprocess.DEVNULL)
print(child.pid, flush=True)
"""
"""A lock holder that starts a long-lived child process and then exits without releasing."""


def lock_file_under(*, slo_home: Path) -> Path:
    """Return the instance lock file that the contract names under one SLO home.

    Args:
        slo_home (Path): The SLO home of the test.

    Returns:
        Path: ``<slo home>/run/desktop-helper.lock``.
    """
    return slo_home / "run" / "desktop-helper.lock"


def read_holder_pid(*, slo_home: Path) -> int:
    """Return the pid that the running holder wrote into the lock file.

    Args:
        slo_home (Path): The SLO home of the test.

    Returns:
        int: The holder's pid.
    """
    return int(lock_file_under(slo_home=slo_home).read_text(encoding="utf-8").strip())


def run_second_helper() -> subprocess.CompletedProcess[bytes]:
    """Run one more ``slo desktop-helper`` to completion with its stdin a closed pipe.

    A helper that is not refused would start, see end of stdin and exit 0, so a test that
    expects a refusal cannot hang on this process. The stdin is a pipe, as the desktop app
    gives it: on macOS asyncio cannot watch ``/dev/null`` and a helper reading it never ends.

    Returns:
        subprocess.CompletedProcess[bytes]: Exit code, stdout and stderr of the second helper.
    """
    return subprocess.run(
        args=list(HELPER_ARGV),
        cwd=str(SLO_ROOT),
        env={**os.environ, "PYTHONPATH": str(SLO_ROOT)},
        input=b"",
        capture_output=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )


def wait_for_file(*, path: Path) -> None:
    """Block until a file exists, or fail after the subprocess timeout.

    Args:
        path (Path): File another process creates.
    """
    deadline: float = time.monotonic() + SUBPROCESS_TIMEOUT_SECONDS
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} was not created in time"
        time.sleep(0.05)


class TestSecondHelperIsRefused:
    """A second helper on the same OS user exits 75 at once while the first keeps serving."""

    async def test_second_helper_exits_75_with_one_stderr_line_when_first_is_serving(
        self,
        desktop_helper: DesktopHelperProcess,
        isolated_slo_home: Path,
    ) -> None:
        """The refusal names the holder's pid, writes nothing to stdout, and the holder still answers."""
        serving: JsonFrame = await desktop_helper.request(operation="list_sessions")
        assert serving["outcome"] == "ok"
        holder_pid: int = read_holder_pid(slo_home=isolated_slo_home)

        second: subprocess.CompletedProcess[bytes] = run_second_helper()

        assert second.returncode == REFUSED_EXIT_CODE
        assert second.stdout == b""
        assert second.stderr.decode(encoding="utf-8") == (
            f"slo desktop-helper: another desktop helper is already running (pid {holder_pid})\n"
        )
        still_serving: JsonFrame = await desktop_helper.request(operation="list_sessions")
        assert still_serving["outcome"] == "ok"

    def test_second_helper_builds_no_store_when_lock_is_held(self, isolated_slo_home: Path) -> None:
        """The lock is taken before any store is built, so a refused helper leaves no channels or sessions."""
        with DesktopHelperInstanceLock.acquire(lock_path=lock_file_under(slo_home=isolated_slo_home)):
            second: subprocess.CompletedProcess[bytes] = run_second_helper()

        assert second.returncode == REFUSED_EXIT_CODE
        assert second.stdout == b""
        assert not (isolated_slo_home / "channels").exists()
        assert not (isolated_slo_home / "sessions").exists()


class TestHelperFailsClosedWithoutTheLock:
    """A helper that cannot create or lock the lock file starts nothing and says why."""

    def test_helper_exits_73_with_one_stderr_line_when_lock_file_cannot_be_created(
        self,
        isolated_slo_home: Path,
    ) -> None:
        """A file where the ``run`` directory belongs blocks the lock: one stderr line, no stdout, no store."""
        (isolated_slo_home / "run").write_text("not a directory", encoding="utf-8")

        helper: subprocess.CompletedProcess[bytes] = run_second_helper()

        stderr_lines: list[str] = helper.stderr.decode(encoding="utf-8").splitlines()
        assert helper.returncode == LOCK_UNAVAILABLE_EXIT_CODE
        assert helper.stdout == b""
        assert len(stderr_lines) == 1, stderr_lines
        assert stderr_lines[0].startswith(
            f"slo desktop-helper: cannot take the instance lock {lock_file_under(slo_home=isolated_slo_home)}: "
        )
        assert not (isolated_slo_home / "channels").exists()
        assert not (isolated_slo_home / "sessions").exists()


class TestLockIsHeldUntilTheProcessExits:
    """The slot stays taken while the helper process is alive, even after it stopped serving."""

    def test_second_helper_is_refused_while_first_process_lingers_after_stdin_close(
        self,
        tmp_path: Path,
        isolated_slo_home: Path,
    ) -> None:
        """A helper that returned on end of stdin but is still alive keeps the lock until it is gone."""
        lingering: subprocess.Popen[bytes] = subprocess.Popen(
            args=[sys.executable, "-c", LINGERING_HELPER_SOURCE, str(tmp_path)],
            cwd=str(SLO_ROOT),
            env={**os.environ, "PYTHONPATH": str(SLO_ROOT)},
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert lingering.stdin is not None
            lingering.stdin.close()
            wait_for_file(path=tmp_path / "served")

            refused: subprocess.CompletedProcess[bytes] = run_second_helper()

            assert lingering.poll() is None, "the first helper process must still be alive"
            assert refused.returncode == REFUSED_EXIT_CODE
            assert refused.stderr.decode(encoding="utf-8") == (
                f"slo desktop-helper: another desktop helper is already running (pid {lingering.pid})\n"
            )
            (tmp_path / "let-go").touch()
            assert lingering.wait(timeout=SUBPROCESS_TIMEOUT_SECONDS) == 0
        finally:
            if lingering.poll() is None:
                lingering.kill()
                lingering.wait()

        successor: subprocess.CompletedProcess[bytes] = run_second_helper()
        assert successor.returncode == 0


class TestHelperStartsAgainAfterHolderExits:
    """Closing the holder's stdin releases the lock, so the next helper starts."""

    async def test_new_helper_starts_when_first_exits_on_stdin_close(
        self,
        tmp_path: Path,
        isolated_slo_home: Path,
    ) -> None:
        """The first helper exits 0 on end of stdin; a new helper then answers a request."""
        async with desktop_helper_process(
            argv=HELPER_ARGV,
            stderr_path=tmp_path / "first.stderr",
        ) as first:
            serving: JsonFrame = await first.request(operation="list_sessions")
            assert serving["outcome"] == "ok"
            first.close_stdin()
            assert await first.wait() == 0

        async with desktop_helper_process(
            argv=HELPER_ARGV,
            stderr_path=tmp_path / "second.stderr",
        ) as second:
            response: JsonFrame = await second.request(operation="list_sessions")

        assert response["outcome"] == "ok"


class TestKilledHolderFreesTheLock:
    """A SIGKILLed holder leaves no stale lock: the kernel frees the flock when the process dies."""

    async def test_new_helper_starts_when_holder_is_sigkilled(
        self,
        tmp_path: Path,
        isolated_slo_home: Path,
    ) -> None:
        """The lock file names the killed holder, yet the next helper starts and answers."""
        async with desktop_helper_process(
            argv=HELPER_ARGV,
            stderr_path=tmp_path / "holder.stderr",
        ) as holder:
            await holder.request(operation="list_sessions")
            os.kill(read_holder_pid(slo_home=isolated_slo_home), signal.SIGKILL)
            assert await holder.wait() == -signal.SIGKILL

        async with desktop_helper_process(
            argv=HELPER_ARGV,
            stderr_path=tmp_path / "successor.stderr",
        ) as successor:
            response: JsonFrame = await successor.request(operation="list_sessions")

        assert response["outcome"] == "ok"


class TestDesktopHelperInstanceLock:
    """The lock class alone, on a real flock over a real file under ``tmp_path``."""

    def test_acquire_when_lock_is_held_raises_already_running_naming_the_holder(self, tmp_path: Path) -> None:
        """A second acquire in the same lock file is refused and carries the holder's pid."""
        lock_path: Path = tmp_path / "run" / "desktop-helper.lock"

        with DesktopHelperInstanceLock.acquire(lock_path=lock_path):
            with pytest.raises(DesktopHelperAlreadyRunningError) as refused:
                DesktopHelperInstanceLock.acquire(lock_path=lock_path)

        assert refused.value.holder_pid == os.getpid()
        assert str(refused.value) == f"another desktop helper is already running (pid {os.getpid()})"

    def test_acquire_after_release_succeeds_when_previous_holder_let_go(self, tmp_path: Path) -> None:
        """Leaving the context manager frees the lock for the next acquirer."""
        lock_path: Path = tmp_path / "run" / "desktop-helper.lock"
        with DesktopHelperInstanceLock.acquire(lock_path=lock_path):
            pass

        with DesktopHelperInstanceLock.acquire(lock_path=lock_path):
            holder_pid: int = int(lock_path.read_text(encoding="utf-8").strip())

        assert holder_pid == os.getpid()

    def test_release_empties_lock_file_so_no_stale_pid_is_reported(self, tmp_path: Path) -> None:
        """A cleanly released lock names no holder, so a later refusal cannot report a dead pid."""
        lock_path: Path = tmp_path / "run" / "desktop-helper.lock"
        with DesktopHelperInstanceLock.acquire(lock_path=lock_path):
            assert lock_path.read_text(encoding="utf-8").strip() == str(os.getpid())

        assert lock_path.read_text(encoding="utf-8") == ""

    def test_acquire_when_holder_pid_is_unreadable_raises_without_pid(self, tmp_path: Path) -> None:
        """A held lock whose file holds no pid is refused with no pid in the message."""
        lock_path: Path = tmp_path / "run" / "desktop-helper.lock"
        lock_path.parent.mkdir(parents=True)
        with lock_path.open(mode="w", encoding="utf-8") as holder_file:
            fcntl.flock(holder_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            holder_file.write("not-a-pid\n")
            holder_file.flush()

            with pytest.raises(DesktopHelperAlreadyRunningError) as refused:
                DesktopHelperInstanceLock.acquire(lock_path=lock_path)

        assert refused.value.holder_pid is None
        assert str(refused.value) == "another desktop helper is already running"

    def test_acquire_when_lock_directory_cannot_be_created_raises_lock_unavailable(
        self, tmp_path: Path
    ) -> None:
        """A file where the lock directory belongs is reported as an unavailable lock, naming the path."""
        (tmp_path / "run").write_text("not a directory", encoding="utf-8")
        lock_path: Path = tmp_path / "run" / "desktop-helper.lock"

        with pytest.raises(DesktopHelperLockUnavailableError) as unavailable:
            DesktopHelperInstanceLock.acquire(lock_path=lock_path)

        assert unavailable.value.lock_path == lock_path
        assert str(unavailable.value).startswith(f"cannot take the instance lock {lock_path}: ")

    def test_acquire_creates_private_lock_file_when_run_directory_is_missing(self, tmp_path: Path) -> None:
        """The missing parents are created and the lock file is readable and writable by its owner only."""
        lock_path: Path = tmp_path / "home" / "run" / "desktop-helper.lock"

        with DesktopHelperInstanceLock.acquire(lock_path=lock_path):
            mode: int = lock_path.stat().st_mode & 0o777

        assert mode == 0o600

    def test_child_process_of_exited_holder_does_not_keep_the_lock(self, tmp_path: Path) -> None:
        """The lock descriptor is not inherited: a child that outlives the holder leaves the slot free."""
        lock_path: Path = tmp_path / "run" / "desktop-helper.lock"
        holder: subprocess.CompletedProcess[bytes] = subprocess.run(
            args=[sys.executable, "-c", HOLDER_WITH_CHILD_SOURCE, str(lock_path)],
            cwd=str(SLO_ROOT),
            env={**os.environ, "PYTHONPATH": str(SLO_ROOT)},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
            check=True,
        )
        child_pid: int = int(holder.stdout)
        try:
            os.kill(child_pid, 0)
            with DesktopHelperInstanceLock.acquire(lock_path=lock_path):
                pass
        finally:
            os.kill(child_pid, signal.SIGKILL)
