"""The shared schedule worker never inherits the identity of the session that started it (113.a.2.12 §3).

A pool child that creates a schedule may be the process that starts the shared worker. The worker outlives
that child and launches every later scheduled ``slo run``, so an inherited ``SLO_PARENT_SESSION_ID`` would
record all of them as sub-agents of one finished orchestrator. The real launcher starts a real process here;
the process is a small script that prints its environment into the worker's diagnostics file.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.slo_agent.orchestrator.spawn_env import CHANNEL_PARENT_ID_ENV, PARENT_SESSION_ID_ENV
from src.schedules.worker_runtime import ScheduleWorkerLocationDAO, SubprocessScheduleWorkerLauncher

_WORKER_EXIT_WAIT_SECONDS: float = 15.0


def _environment_printing_interpreter(*, directory: Path) -> Path:
    """Write an executable that ignores its arguments and prints its environment.

    Args:
        directory (Path): Directory that receives the script.

    Returns:
        Path: The executable the launcher runs in place of Python.
    """
    interpreter: Path = directory / "print-environment"
    interpreter.write_text("#!/bin/sh\nenv\n", encoding="utf-8")
    interpreter.chmod(0o700)
    return interpreter


def _launched_worker_environment(*, tmp_path: Path) -> dict[str, str]:
    """Start the worker through the real launcher and return the environment it received.

    Args:
        tmp_path (Path): Test temp directory holding the schedules directory.

    Returns:
        dict[str, str]: The launched process's environment, by variable name.
    """
    schedules_dir: Path = tmp_path / "schedules"
    schedules_dir.mkdir()
    location: ScheduleWorkerLocationDAO = ScheduleWorkerLocationDAO.from_paths(
        db_path=schedules_dir / "schedules.db",
        channel_db_path=tmp_path / "channels.db",
        history_root=tmp_path / "history",
    )
    launcher: SubprocessScheduleWorkerLauncher = SubprocessScheduleWorkerLauncher(
        interpreter=_environment_printing_interpreter(directory=tmp_path),
    )

    process: subprocess.Popen[bytes] = launcher.launch(launch_id=str(uuid4()), location=location)
    process.wait(timeout=_WORKER_EXIT_WAIT_SECONDS)

    lines: list[str] = location.log_path.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


class TestScheduleWorkerDropsLaunchLineage:
    """The worker belongs to no session, so it carries no parent session id."""

    def test_worker_started_by_a_pool_child_does_not_inherit_the_parent_session_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A creator that is a pool child passes neither its parent session id nor its channel parent on."""
        monkeypatch.setenv(PARENT_SESSION_ID_ENV, str(uuid4()))
        monkeypatch.setenv(CHANNEL_PARENT_ID_ENV, str(uuid4()))
        monkeypatch.setenv("SLO_HOME", str(tmp_path / "home"))

        environment: dict[str, str] = _launched_worker_environment(tmp_path=tmp_path)

        assert "SLO_HOME" in environment
        assert CHANNEL_PARENT_ID_ENV not in environment
        assert PARENT_SESSION_ID_ENV not in environment
