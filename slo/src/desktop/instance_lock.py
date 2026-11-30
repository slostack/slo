"""One desktop helper per OS user per machine (113.a.2.11 §3).

``slo desktop-helper`` takes an exclusive ``flock`` on ``<slo home>/run/desktop-helper.lock``
before it builds any store, and holds it until the process exits. The holder writes its pid
into the file so a refused helper can name it. The kernel drops a ``flock`` when its last
file descriptor closes, so a crash or SIGKILL frees the slot without a cleanup step.

The descriptor is non-inheritable (PEP 446), so a child process started by the helper never
keeps the lock alive after the helper exits. The helper never forks without exec.

The lock fails closed: when the file cannot be created or locked, ``acquire`` raises
``DesktopHelperLockUnavailableError`` and the helper does not start.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from types import TracebackType
from typing import Optional, Self

__all__ = [
    "DesktopHelperAlreadyRunningError",
    "DesktopHelperInstanceLock",
    "DesktopHelperLockUnavailableError",
]

_PID_READ_LIMIT_BYTES: int = 32
"""Longest lock-file content read as a pid; a pid is a few digits, so longer content is not a pid."""


class DesktopHelperAlreadyRunningError(Exception):
    """Another desktop helper of this OS user already holds the instance lock.

    ``DesktopHelperInstanceLock.acquire`` raises it before anything is built. The CLI prints it
    on stderr and exits 75 (``DESKTOP_HELPER_ALREADY_RUNNING_EXIT_CODE``).
    """

    def __init__(self, *, holder_pid: Optional[int]) -> None:
        """Describe the refusal, naming the holder when its pid could be read.

        Args:
            holder_pid (Optional[int]): The pid the holder wrote into the lock file. None when the
                file holds no positive integer, for example while the holder has the lock but has
                not written its pid yet.
        """
        self.holder_pid: Optional[int] = holder_pid
        super().__init__(_refusal_message(holder_pid=holder_pid))


class DesktopHelperLockUnavailableError(Exception):
    """The lock file could not be created or locked, for a reason other than another holder.

    ``DesktopHelperInstanceLock.acquire`` raises it before anything is built. Without the lock the
    one-helper rule cannot be enforced, so the CLI prints it on stderr and exits 73
    (``DESKTOP_HELPER_LOCK_UNAVAILABLE_EXIT_CODE``) instead of serving.
    """

    def __init__(self, *, lock_path: Path, reason: str) -> None:
        """Describe which lock file is unavailable and why.

        Args:
            lock_path (Path): The lock file that could not be created or locked.
            reason (str): The operating system's reason, for example ``Permission denied``.
        """
        self.lock_path: Path = lock_path
        self.reason: str = reason
        super().__init__(f"cannot take the instance lock {lock_path}: {reason}")


class DesktopHelperInstanceLock:
    """The process-lifetime claim on the one desktop helper slot of an OS user on this machine.

    WHO: ``slo desktop-helper`` (``src/cli/desktop_commands.py``) acquires it in its CLI callback,
    before ``run_default_helper`` builds any store, and holds it while the helper serves.
    WHEN: from startup until the process exits. The helper never releases it: the kernel ends the
    claim when the process is gone, however it exits, so a process that lingers after serving still
    occupies the slot. ``release`` and the ``with`` block end the claim earlier, for callers that
    own a shorter scope (tests). The object holds a plain descriptor number, so garbage collection
    of the object does not close it.
    DATA: the file carries only the holder's pid, for the refusal message. The lock is the kernel's
    ``flock``, so a stale pid in the file never grants or denies the lock.
    """

    def __init__(self, *, file_descriptor: int) -> None:
        """Wrap a descriptor that already holds the exclusive flock.

        Args:
            file_descriptor (int): Open lock-file descriptor holding ``flock(LOCK_EX)``.
        """
        self._file_descriptor: Optional[int] = file_descriptor

    @classmethod
    def acquire(cls, *, lock_path: Path) -> DesktopHelperInstanceLock:
        """Take the exclusive lock, or refuse at once without waiting for the holder.

        WHO: the desktop helper CLI callback, once per process start.
        WHEN: before any store, session or stdout reservation is built.

        Creates the ``run`` directory and the lock file when missing. On success it replaces the
        file's content with this process's pid.

        Args:
            lock_path (Path): The lock file, normally ``<slo home>/run/desktop-helper.lock``.

        Returns:
            DesktopHelperInstanceLock: The held lock. Release it with ``release`` or leave a ``with`` block.

        Raises:
            DesktopHelperAlreadyRunningError: Another process holds the lock.
            DesktopHelperLockUnavailableError: The file cannot be created, opened, locked or written
                for any reason other than contention.
        """
        try:
            file_descriptor: int = _open_lock_file(lock_path=lock_path)
        except OSError as failure:
            raise DesktopHelperLockUnavailableError(
                lock_path=lock_path, reason=_reason_of(failure=failure)
            ) from failure
        try:
            fcntl.flock(file_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as contention:
            holder_pid: Optional[int] = _read_holder_pid(file_descriptor=file_descriptor)
            os.close(file_descriptor)
            raise DesktopHelperAlreadyRunningError(holder_pid=holder_pid) from contention
        except OSError as failure:
            os.close(file_descriptor)
            raise DesktopHelperLockUnavailableError(
                lock_path=lock_path, reason=_reason_of(failure=failure)
            ) from failure
        try:
            _write_holder_pid(file_descriptor=file_descriptor)
        except OSError as failure:
            os.close(file_descriptor)
            raise DesktopHelperLockUnavailableError(
                lock_path=lock_path, reason=_reason_of(failure=failure)
            ) from failure
        return cls(file_descriptor=file_descriptor)

    def release(self) -> None:
        """Empty the lock file, then drop the flock. Calling it again does nothing.

        WHO: a caller that owns a scope shorter than its process, through ``with`` or directly.
        The desktop helper itself never calls it; its claim ends with its process.
        WHEN: once the holder no longer needs the slot. The pid is cleared before the lock is
        dropped, so a refused helper never names a holder that has already let go.
        """
        if self._file_descriptor is None:
            return
        try:
            os.ftruncate(self._file_descriptor, 0)
        finally:
            os.close(self._file_descriptor)
            self._file_descriptor = None

    def __enter__(self) -> Self:
        """Return the held lock so ``with DesktopHelperInstanceLock.acquire(...)`` binds it.

        Returns:
            Self: This held lock.
        """
        return self

    def __exit__(
        self,
        exception_type: Optional[type[BaseException]],
        exception: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        """Release the lock when the block ends; an exception from the block still propagates.

        Args:
            exception_type (Optional[type[BaseException]]): Exception class leaving the block, if any.
            exception (Optional[BaseException]): Exception leaving the block, if any.
            traceback (Optional[TracebackType]): Traceback of that exception, if any.
        """
        self.release()


def _refusal_message(*, holder_pid: Optional[int]) -> str:
    """Return the refusal text without the program prefix, which the CLI adds.

    Args:
        holder_pid (Optional[int]): The holder's pid, or None when it is unknown.

    Returns:
        str: ``another desktop helper is already running (pid N)``, or without the pid clause.
    """
    if holder_pid is None:
        return "another desktop helper is already running"
    return f"another desktop helper is already running (pid {holder_pid})"


def _open_lock_file(*, lock_path: Path) -> int:
    """Open the lock file for reading and writing, creating it and its directory when missing.

    The file is created owner-only (0600). ``os.open`` returns a non-inheritable descriptor.

    Args:
        lock_path (Path): The lock file.

    Returns:
        int: The open descriptor; the caller closes it or keeps it as the lock.

    Raises:
        OSError: The directory or the file cannot be created or opened.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)


def _reason_of(*, failure: OSError) -> str:
    """Return the operating system's one-line reason for a failed lock-file call.

    Args:
        failure (OSError): The error raised by the failed call.

    Returns:
        str: ``failure.strerror`` such as ``Permission denied``, or the error's text when it has none.
    """
    return failure.strerror or str(failure)


def _read_holder_pid(*, file_descriptor: int) -> Optional[int]:
    """Return the holder's pid from the lock file, read through a descriptor on the same file.

    The read is not atomic with the holder's write. Just after a new holder took the lock the file
    can be empty (no pid is reported) or still hold the pid of a previous holder that died without
    clearing it. The pid is for the message only and never decides who holds the lock.

    Args:
        file_descriptor (int): Descriptor the refused helper opened on the lock file.

    Returns:
        Optional[int]: The positive pid the holder wrote, or None when the content is empty, not a
            positive integer, or unreadable.
    """
    try:
        raw: bytes = os.pread(file_descriptor, _PID_READ_LIMIT_BYTES, 0)
        pid: int = int(raw.decode(encoding="ascii"))
    except (OSError, ValueError):
        return None
    return pid if pid > 0 else None


def _write_holder_pid(*, file_descriptor: int) -> None:
    """Replace the lock file's content with this process's pid, for a later refusal to name.

    Args:
        file_descriptor (int): Descriptor that holds the flock. Truncation first removes a longer pid
            left by a holder that was SIGKILLed before it could clear the file.
    """
    os.ftruncate(file_descriptor, 0)
    os.pwrite(file_descriptor, f"{os.getpid()}\n".encode(encoding="ascii"), 0)
