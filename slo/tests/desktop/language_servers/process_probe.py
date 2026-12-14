"""Poll real process state on Linux and macOS, treating zombies as gone."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Sequence


def assert_all_gone(*, pids: Sequence[int], within_seconds: float) -> None:
    """Assert that none of the given PIDs still names a live process by the deadline."""
    deadline = time.monotonic() + within_seconds
    while live_pids := _live_pids(pids=pids):
        remaining_seconds = deadline - time.monotonic()
        assert remaining_seconds > 0, f"Processes still alive after {within_seconds}s: {live_pids}"
        time.sleep(min(0.02, remaining_seconds))


def _live_pids(*, pids: Sequence[int]) -> list[int]:
    """Return the requested PIDs that exist and have not entered zombie state."""
    if not pids:
        return []
    process_status = subprocess.run(
        args=["/bin/ps", "-o", "pid=", "-o", "stat=", "-p", ",".join(map(str, pids))],
        capture_output=True,
        text=True,
        check=False,
        timeout=1,
    )
    # ps exits 1 when none of the requested processes exists.
    assert process_status.returncode in (0, 1) and not process_status.stderr, process_status.stderr
    return [
        int(pid)
        for pid, status in (line.split() for line in process_status.stdout.splitlines())
        if not status.startswith("Z")
    ]
