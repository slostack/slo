"""Poll real process state on Linux and macOS, treating zombies as gone."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Sequence

# Allow for process and test-worker scheduling delays on loaded CI runners.
CLEANUP_CI_BUFFER_SECONDS: float = 3.0


def assert_all_gone(*, pids: Sequence[int], within_seconds: float, started_at: float | None = None) -> None:
    """Require that none of the given PIDs still names a live process.

    Args:
        pids (Sequence[int]): Processes to check; zombies count as gone.
        within_seconds (float): Time limit for observing cleanup.
        started_at (float, optional): Monotonic timestamp immediately before the cleanup
            trigger. Defaults to None, which bounds only the polling wait.

    Raises:
        AssertionError: Cleanup was not observed within the limit.
    """
    wait_started_at: float = time.monotonic() if started_at is None else started_at
    while True:
        live_pids: list[int] = _live_pids(pids=pids)
        elapsed_seconds: float = time.monotonic() - wait_started_at
        if not live_pids and (started_at is None or elapsed_seconds <= within_seconds):
            return
        assert elapsed_seconds < within_seconds, (
            f"Cleanup not confirmed after {elapsed_seconds:.3f}s (limit {within_seconds:.3f}s); "
            f"live PIDs at last check: {live_pids}"
        )
        time.sleep(min(0.02, within_seconds - elapsed_seconds))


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
