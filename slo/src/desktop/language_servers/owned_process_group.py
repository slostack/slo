"""Own a language server or install step and clean up its entire process group."""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import signal
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final

OWNED_GROUP_TERM_GRACE_SECONDS: Final[float] = 2.0


class OwnedProcessGroup:
    """A leader with piped output and a group whose lifetime belongs to its owner."""

    def __init__(self, *, leader: asyncio.subprocess.Process) -> None:
        """Adopt a leader started with ``start_new_session``; use ``spawn`` instead.

        Args:
            leader (asyncio.subprocess.Process): The new group's leader, whose pid is the pgid.
        """
        self._leader = leader
        self._pgid = leader.pid
        self._termination: asyncio.Task[None] | None = None

    @classmethod
    async def spawn(
        cls,
        *,
        argv: Sequence[str],
        cwd: Path,
        environment: Mapping[str, str] | None,
        with_stdin: bool,
        merge_stderr: bool,
    ) -> OwnedProcessGroup:
        """Start a new group from the owner's event-loop thread, with no inherited lock fd.

        On Linux the leader arms the parent-death signal before exec. This follows the
        spawning thread, so the owner must not spawn through a worker thread.

        Args:
            argv (Sequence[str]): Command and arguments; ``argv[0]`` is resolved on the child's PATH.
            cwd (Path): The leader's working directory.
            environment (Mapping[str, str] | None): The child's environment, or None to inherit.
            with_stdin (bool): Pipe the leader's stdin; otherwise it reads /dev/null.
            merge_stderr (bool): Merge stderr into ``leader_output``; otherwise discard it.

        Returns:
            OwnedProcessGroup: The owner of the new group.

        Raises:
            FileNotFoundError: The executable cannot be found on the child's PATH.
            OSError: The operating system refused the launch.
        """
        executable = _find_executable(command=argv[0], cwd=cwd, environment=environment)
        launch = [executable, *argv[1:]]
        if sys.platform == "linux":
            launch = [
                sys.executable,
                "-I",
                "-m",
                "src.desktop.language_servers.parent_death_exec",
                "--parent-pid",
                str(os.getpid()),
                "--",
                *launch,
            ]
        leader = await asyncio.create_subprocess_exec(
            *launch,
            cwd=cwd,
            env=environment,
            start_new_session=True,
            close_fds=True,
            stdin=asyncio.subprocess.PIPE if with_stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.DEVNULL,
        )
        return cls(leader=leader)

    @property
    def leader_input(self) -> asyncio.StreamWriter | None:
        """The leader's stdin pipe, or None when spawned without stdin."""
        return self._leader.stdin

    @property
    def leader_output(self) -> asyncio.StreamReader:
        """The leader's stdout pipe, with stderr merged when requested."""
        assert self._leader.stdout is not None  # spawn always pipes stdout
        return self._leader.stdout

    async def wait_leader(self) -> int:
        """Return the leader's reaped status independently of pipe EOF."""
        # Process.wait() can wait for pipe closure if called before exit. The
        # child watcher sets returncode on reap even when a descendant holds stdout.
        while (returncode := self._leader.returncode) is None:
            await asyncio.sleep(0.01)
        return returncode

    async def terminate(self, *, grace_seconds: float) -> None:
        """Signal the group once and share cleanup with any concurrent callers.

        The first call runs SIGTERM → grace → SIGKILL; later calls await that run.
        Never raises for a vanished or foreign group.

        Args:
            grace_seconds (float): How long the leader may take to exit after SIGTERM.
        """
        if self._termination is None:
            self._termination = asyncio.create_task(self._terminate(grace_seconds=grace_seconds))
        # Cancelling a waiter must not cancel the group's cleanup.
        await asyncio.shield(self._termination)

    async def _terminate(self, *, grace_seconds: float) -> None:
        """Send TERM, give the leader its grace, then KILL even if the leader exited."""
        self._signal_group(group_signal=signal.SIGTERM)
        with suppress(TimeoutError):
            await asyncio.wait_for(self.wait_leader(), timeout=grace_seconds)
        self.kill_group_now()
        await self.wait_leader()

    def kill_group_now(self) -> None:
        """Send SIGKILL to the group without touching event-loop state."""
        self._signal_group(group_signal=signal.SIGKILL)

    def _signal_group(self, *, group_signal: signal.Signals) -> None:
        """Best-effort group signal, even if the leader has already exited."""
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(self._pgid, group_signal)


def _find_executable(*, command: str, cwd: Path, environment: Mapping[str, str] | None) -> str:
    """Resolve the command and relative PATH entries against the child's cwd."""
    child_cwd = cwd.absolute()
    search_path = os.pathsep.join(str(child_cwd / entry) for entry in os.get_exec_path(env=environment))
    candidate = str(child_cwd / command) if os.path.dirname(command) else command
    executable = shutil.which(cmd=candidate, path=search_path)
    if executable is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), command)
    return executable
