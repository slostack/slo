"""Forward remote stop to the detached host's existing shutdown channel."""

import asyncio
import os
import stat
from pathlib import Path
from typing import Optional

from src.agents.slo_agent.session_host.protocol import HostShutdownFrameDAO
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseDAO
from src.desktop.protocol import DesktopRequestError, SessionHostShutdownPayloadDAO
from src.desktop.sessions.finder import LiveSessionFinder

_DIRECTORY_FLAGS: int = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class SessionStopForwarder:
    """Find a detached host by live lease pid and write one shutdown frame."""

    def __init__(self, *, finder: LiveSessionFinder, launch_root: Path) -> None:
        """Use the finder for liveness and scan the shim's launch root for stdin.

        Args:
            finder (LiveSessionFinder): Authority on which sessions are live.
            launch_root (Path): Folder holding the shim's per-session launch directories.
        """
        self._finder: LiveSessionFinder = finder
        self._launch_root: Path = launch_root

    async def forward_shutdown(self, *, payload: SessionHostShutdownPayloadDAO) -> None:
        """Write shutdown to the live host, or raise ``session_unavailable``.

        Args:
            payload (SessionHostShutdownPayloadDAO): Names the session to stop.

        Raises:
            DesktopRequestError: ``session_unavailable`` when no live lease, matching launch directory
                or writable stdin pipe exists, or the write failed.
        """
        lease: Optional[SessionOwnershipLeaseDAO] = await self._finder.find_live_lease(
            session_id=payload.session_id
        )
        try:
            if lease is not None and await asyncio.to_thread(self._write_to_host, pid=lease.pid):
                return
        except OSError as error:
            raise self._unavailable() from error
        raise self._unavailable()

    def _write_to_host(self, *, pid: int) -> bool:
        """Scan in name order and stop after the first successful write."""
        root_fd: int = os.open(self._launch_root, _DIRECTORY_FLAGS)
        try:
            for name in sorted(os.listdir(root_fd)):
                if self._write_in_launch_directory(root_fd=root_fd, name=name, pid=pid):
                    return True
            return False
        finally:
            os.close(root_fd)

    @classmethod
    def _write_in_launch_directory(cls, *, root_fd: int, name: str, pid: int) -> bool:
        """Pin the directory so replacing a path cannot redirect pid or stdin outside it."""
        try:
            launch_fd: int = os.open(name, _DIRECTORY_FLAGS, dir_fd=root_fd)
        except OSError:
            return False
        try:
            return cls._pid_matches(launch_fd=launch_fd, pid=pid) and cls._write_shutdown(launch_fd=launch_fd)
        finally:
            os.close(launch_fd)

    @staticmethod
    def _pid_matches(*, launch_fd: int, pid: int) -> bool:
        """Ignore malformed or unreadable pid files without blocking on a substituted FIFO."""
        try:
            fd: int = os.open("pid", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=launch_fd)
            try:
                return stat.S_ISREG(os.fstat(fd).st_mode) and int(os.read(fd, 64)) == pid
            finally:
                os.close(fd)
        except (OSError, ValueError):
            return False

    @staticmethod
    def _write_shutdown(*, launch_fd: int) -> bool:
        """Skip unavailable FIFOs (including ENXIO), but report a failed write."""
        try:
            fd: int = os.open("stdin", os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=launch_fd)
        except OSError:
            return False
        try:
            if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                return False
            line: bytes = (HostShutdownFrameDAO().model_dump_json() + "\n").encode("utf-8")
            return os.write(fd, line) == len(line)
        finally:
            os.close(fd)

    @staticmethod
    def _unavailable() -> DesktopRequestError:
        """Keep launch paths and operating-system errors off the wire."""
        return DesktopRequestError(code="session_unavailable", message="This session cannot be stopped.")
