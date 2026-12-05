"""Cancellation-safe cross-process connector locks and canonical lock ordering."""

from __future__ import annotations

import asyncio
import contextvars
import fcntl
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path
from typing import AsyncIterator, Optional
from uuid import uuid4

from src.connectors.dao import LockWaitLimitsDAO, SessionLeaseTokenDAO
from src.connectors.errors import ConnectorBusyError, ConnectorSecurityError

# A free session lease must never be reported busy because a loaded host started its flock worker
# slowly, yet a lease held by another owner is reported busy quickly (CI runner: 6 vCPUs, 2 jobs).
_SESSION_LEASE_STARTUP_BUDGET_SECONDS: float = 10.0
_SESSION_LEASE_CONTENTION_WINDOW_SECONDS: float = 0.1
_SESSION_LEASE_WAIT_LIMITS: LockWaitLimitsDAO = LockWaitLimitsDAO(
    startup_budget_seconds=_SESSION_LEASE_STARTUP_BUDGET_SECONDS,
    contention_window_seconds=_SESSION_LEASE_CONTENTION_WINDOW_SECONDS,
)


class _LockUnavailableError(Exception):
    """A bounded acquisition gave up before the lock was held; raised only before a lock is owned."""


class _FlockOutcome(Enum):
    """How one flock worker finished."""

    ACQUIRED = "acquired"
    CONTENDED = "contended"
    STOPPED = "stopped"


class _LockRank(int, Enum):
    """Canonical connector lock order from provider ownership to native session."""

    PROVIDER = 1
    REFRESH = 2
    LIFECYCLE = 3
    SESSION = 4


_held_lock_ranks: contextvars.ContextVar[tuple[_LockRank, ...]] = contextvars.ContextVar(
    "connector_held_lock_ranks",
    default=(),
)
_held_lock_owner: contextvars.ContextVar[Optional[asyncio.Task[object]]] = contextvars.ContextVar(
    "connector_held_lock_owner",
    default=None,
)


class CrossProcessFileLock:
    """Own one no-follow lock file and settle blocking flock work under cancellation."""

    def __init__(self, *, path: Path, poll_interval_seconds: float = 0.01) -> None:
        """Prepare one inert lock object without creating its parent directory.

        Args:
            path (Path): Lock file path owned by this lock.
            poll_interval_seconds (float, optional): Worker poll interval. Defaults to 0.01.
        """
        self._path: Path = path
        self._poll_interval_seconds: float = poll_interval_seconds
        self._file_descriptor: Optional[int] = None
        self._worker: Optional[ThreadPoolExecutor] = None
        self._acquire_lock: asyncio.Lock = asyncio.Lock()
        self._is_acquired: bool = False

    async def acquire(self, *, exclusive: bool, wait_limits: Optional[LockWaitLimitsDAO] = None) -> None:
        """Acquire flock on a dedicated thread and settle the worker before cancellation returns.

        Args:
            exclusive (bool): Whether to acquire ``LOCK_EX`` instead of ``LOCK_SH``.
            wait_limits (Optional[LockWaitLimitsDAO]): Start-up budget and contention window.
                Defaults to ``None``, which waits for another owner without limit.

        Raises:
            OSError: The path is unsafe or the lock cannot be opened.
            _LockUnavailableError: Within ``wait_limits``, another owner kept the lock past the
                contention window, or start-up exhausted its budget. Nothing stays held.
            asyncio.CancelledError: Acquisition was cancelled after worker settlement and fd cleanup.
        """
        async with self._acquire_lock:
            if self._is_acquired:
                raise RuntimeError("CrossProcessFileLock is already acquired")
            file_descriptor: int = self._open_lock_file()
            stop_event: threading.Event = threading.Event()
            loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
            worker: ThreadPoolExecutor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="connector-flock",
            )
            self._worker = worker
            lock_operation: int = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            lock_future: asyncio.Future[_FlockOutcome] = loop.run_in_executor(
                worker,
                partial(
                    self._acquire_flock_until_stopped,
                    file_descriptor=file_descriptor,
                    lock_operation=lock_operation,
                    stop_event=stop_event,
                    contention_window_seconds=(
                        wait_limits.contention_window_seconds if wait_limits is not None else None
                    ),
                ),
            )
            try:
                async with asyncio.timeout(
                    wait_limits.startup_budget_seconds if wait_limits is not None else None
                ):
                    flock_outcome: _FlockOutcome = await asyncio.shield(lock_future)
            except asyncio.CancelledError:
                stop_event.set()
                try:
                    flock_outcome = await self._settle_flock_future(lock_future=lock_future)
                except BaseException:
                    flock_outcome = _FlockOutcome.STOPPED
                try:
                    if flock_outcome is _FlockOutcome.ACQUIRED:
                        fcntl.flock(file_descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(file_descriptor)
                    worker.shutdown(wait=True)
                    self._worker = None
                raise
            except BaseException as error:
                stop_event.set()
                try:
                    await self._settle_flock_future(lock_future=lock_future)
                except BaseException:
                    pass
                # Closing the only descriptor also drops a flock the worker took at the deadline.
                os.close(file_descriptor)
                worker.shutdown(wait=True)
                self._worker = None
                if isinstance(error, TimeoutError):
                    raise _LockUnavailableError("lock start-up budget exhausted") from None
                raise
            if flock_outcome is not _FlockOutcome.ACQUIRED:
                os.close(file_descriptor)
                worker.shutdown(wait=True)
                self._worker = None
                if flock_outcome is _FlockOutcome.CONTENDED:
                    raise _LockUnavailableError("lock held by another owner")
                raise RuntimeError("flock worker stopped without cancellation")
            self._file_descriptor = file_descriptor
            self._is_acquired = True

    async def release(self) -> None:
        """Unlock and close the descriptor after any successful acquisition.

        Raises:
            RuntimeError: No lock descriptor is owned by this object.
        """
        file_descriptor: Optional[int] = self._file_descriptor
        if file_descriptor is None or not self._is_acquired:
            raise RuntimeError("CrossProcessFileLock is not acquired")
        self._file_descriptor = None
        self._is_acquired = False
        worker: Optional[ThreadPoolExecutor] = self._worker
        self._worker = None
        try:
            fcntl.flock(file_descriptor, fcntl.LOCK_UN)
        finally:
            os.close(file_descriptor)
            if worker is not None:
                worker.shutdown(wait=True)

    def _open_lock_file(self) -> int:
        """Create and verify a private regular no-follow lock file."""
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._path.parent, mode=0o700, follow_symlinks=False)
        file_descriptor: int = os.open(
            path=str(self._path),
            flags=os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            mode=0o600,
        )
        if not stat.S_ISREG(os.fstat(file_descriptor).st_mode):
            os.close(file_descriptor)
            raise ConnectorSecurityError("unsafe_lock_file")
        os.fchmod(file_descriptor, 0o600)
        return file_descriptor

    def _acquire_flock_until_stopped(
        self,
        *,
        file_descriptor: int,
        lock_operation: int,
        stop_event: threading.Event,
        contention_window_seconds: Optional[float],
    ) -> _FlockOutcome:
        """Poll nonblocking flock until acquired, stopped, or held elsewhere past the window.

        The contention window starts at the first attempt that finds the lock held, never at
        submission, so a slowly started worker is not mistaken for contention. Each poll tries
        flock before checking the window, so a lock freed during a long deschedule is taken.
        """
        contended_since: Optional[float] = None
        while not stop_event.is_set():
            try:
                fcntl.flock(file_descriptor, lock_operation | fcntl.LOCK_NB)
                return _FlockOutcome.ACQUIRED
            except BlockingIOError:
                contended_since = time.monotonic() if contended_since is None else contended_since
            if (
                contention_window_seconds is not None
                and time.monotonic() - contended_since >= contention_window_seconds
            ):
                return _FlockOutcome.CONTENDED
            stop_event.wait(self._poll_interval_seconds)
        return _FlockOutcome.STOPPED

    @staticmethod
    async def _settle_flock_future(*, lock_future: asyncio.Future[_FlockOutcome]) -> _FlockOutcome:
        """Wait for a flock worker despite further cancellation requests."""
        while not lock_future.done():
            try:
                await asyncio.shield(lock_future)
            except asyncio.CancelledError:
                continue
        return lock_future.result()

    async def __aenter__(self) -> "CrossProcessFileLock":
        """Acquire an exclusive lock for the async context manager."""
        await self.acquire(exclusive=True)
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        """Release the lock when the async context ends."""
        await self.release()


class ConnectorLockManager:
    """Enforce provider → refresh → lifecycle → session lock acquisition order."""

    def __init__(self, *, locks_dir: Path) -> None:
        """Prepare lazy lock-file and in-process lock ownership under one directory.

        Args:
            locks_dir (Path): Directory created privately only when a lock is first acquired.
        """
        self._locks_dir: Path = locks_dir
        self._file_locks_by_path: dict[Path, CrossProcessFileLock] = {}
        self._coroutine_locks_by_path: dict[Path, asyncio.Lock] = {}
        self._active_session_leases: dict[str, SessionLeaseTokenDAO] = {}

    @asynccontextmanager
    async def provider_lock(self, *, provider_key: str) -> AsyncIterator[None]:
        """Hold an exclusive provider-level lock before connection-specific locks."""
        lock_path: Path = self._locks_dir / f"provider-{provider_key}.lock"
        async with self._ranked_file_lock(path=lock_path, rank=_LockRank.PROVIDER, exclusive=True):
            yield

    @asynccontextmanager
    async def refresh_lock(self, *, connection_id: str) -> AsyncIterator[None]:
        """Hold one connection's exclusive refresh lock across token network I/O."""
        lock_path: Path = self._locks_dir / f"{connection_id}.refresh.lock"
        async with self._ranked_file_lock(path=lock_path, rank=_LockRank.REFRESH, exclusive=True):
            yield

    @asynccontextmanager
    async def lifecycle_lock(self, *, connection_id: str, exclusive: bool) -> AsyncIterator[None]:
        """Hold one connection's shared admission or exclusive lifecycle lock."""
        lock_path: Path = self._locks_dir / f"{connection_id}.lifecycle.lock"
        async with self._ranked_file_lock(path=lock_path, rank=_LockRank.LIFECYCLE, exclusive=exclusive):
            yield

    @asynccontextmanager
    async def session_lease(
        self,
        *,
        connection_id: str,
        borrowed_lease: Optional[SessionLeaseTokenDAO] = None,
    ) -> AsyncIterator[SessionLeaseTokenDAO]:
        """Own or safely borrow a connection's exclusive local session lease.

        Args:
            connection_id (str): Connection whose native session is protected.
            borrowed_lease (Optional[SessionLeaseTokenDAO]): Same-owner active lease when borrowing. Defaults to ``None``.

        Raises:
            ConnectorSecurityError: A borrowed token is not the active same-owner lease.
            ConnectorBusyError: ``session_lease_busy`` when another owner keeps the lease past
                ``_SESSION_LEASE_CONTENTION_WINDOW_SECONDS`` or acquisition outlasts
                ``_SESSION_LEASE_STARTUP_BUDGET_SECONDS``.
        """
        active_lease: Optional[SessionLeaseTokenDAO] = self._active_session_leases.get(connection_id)
        if borrowed_lease is not None:
            if active_lease != borrowed_lease:
                raise ConnectorSecurityError("forged_session_lease")
            yield borrowed_lease
            return
        lock_path: Path = self._locks_dir / f"{connection_id}.session.lock"
        # Only acquisition raises the private error: SESSION is the top rank, so the body cannot
        # take another lock from this manager, and other managers translate their own.
        try:
            async with self._ranked_file_lock(
                path=lock_path, rank=_LockRank.SESSION, exclusive=True, wait_limits=_SESSION_LEASE_WAIT_LIMITS
            ):
                session_lease: SessionLeaseTokenDAO = SessionLeaseTokenDAO(
                    connection_id=connection_id,
                    lease_id=str(uuid4()),
                    acquired_at=datetime.now(timezone.utc),
                )
                self._active_session_leases[connection_id] = session_lease
                try:
                    yield session_lease
                finally:
                    self._active_session_leases.pop(connection_id, None)
        except _LockUnavailableError:
            raise ConnectorBusyError("session_lease_busy") from None

    @asynccontextmanager
    async def _ranked_file_lock(
        self,
        *,
        path: Path,
        rank: _LockRank,
        exclusive: bool,
        wait_limits: Optional[LockWaitLimitsDAO] = None,
    ) -> AsyncIterator[None]:
        """Validate lock rank, serialize in-process access, and own one flock lifecycle.

        Raises:
            _LockUnavailableError: ``wait_limits`` expired before the lock was held.
        """
        self._ensure_lock_rank_ascending(rank=rank)
        coroutine_lock: asyncio.Lock = self._coroutine_lock_for(path=path)
        await self._acquire_coroutine_gate(coroutine_lock=coroutine_lock, wait_limits=wait_limits)
        try:
            current_task: Optional[asyncio.Task[object]] = asyncio.current_task()
            held_lock_ranks: tuple[_LockRank, ...] = _held_lock_ranks.get()
            if _held_lock_owner.get() is not current_task:
                held_lock_ranks = ()
            owner_token: contextvars.Token[Optional[asyncio.Task[object]]] = _held_lock_owner.set(
                current_task
            )
            rank_token: contextvars.Token[tuple[_LockRank, ...]] = _held_lock_ranks.set(
                (*held_lock_ranks, rank)
            )
            file_lock: CrossProcessFileLock = self._file_lock_for(path=path)
            try:
                await file_lock.acquire(exclusive=exclusive, wait_limits=wait_limits)
                try:
                    yield
                finally:
                    await file_lock.release()
            finally:
                _held_lock_ranks.reset(rank_token)
                _held_lock_owner.reset(owner_token)
        finally:
            coroutine_lock.release()

    @staticmethod
    async def _acquire_coroutine_gate(
        *, coroutine_lock: asyncio.Lock, wait_limits: Optional[LockWaitLimitsDAO]
    ) -> None:
        """Enter the in-process gate; with limits, a same-process owner counts as contention.

        A free gate is taken without suspending, so only a waiting caller meets the window.

        Raises:
            _LockUnavailableError: Another task kept the gate past the contention window.
        """
        if wait_limits is None:
            await coroutine_lock.acquire()
            return
        try:
            async with asyncio.timeout(wait_limits.contention_window_seconds):
                await coroutine_lock.acquire()
        except TimeoutError:
            raise _LockUnavailableError("lock held by another task") from None

    def _ensure_lock_rank_ascending(self, *, rank: _LockRank) -> None:
        """Reject equal or descending lock ranks in the current async context."""
        current_task: Optional[asyncio.Task[object]] = asyncio.current_task()
        held_lock_ranks: tuple[_LockRank, ...] = _held_lock_ranks.get()
        if _held_lock_owner.get() is not current_task:
            return
        if held_lock_ranks and rank <= max(held_lock_ranks):
            raise ConnectorSecurityError("lock_order_violation")

    def _coroutine_lock_for(self, *, path: Path) -> asyncio.Lock:
        """Return the process-local coroutine gate for one lock path."""
        coroutine_lock: Optional[asyncio.Lock] = self._coroutine_locks_by_path.get(path)
        if coroutine_lock is None:
            coroutine_lock = asyncio.Lock()
            self._coroutine_locks_by_path[path] = coroutine_lock
        return coroutine_lock

    def _file_lock_for(self, *, path: Path) -> CrossProcessFileLock:
        """Return the lazily assembled flock owner for one lock path."""
        file_lock: Optional[CrossProcessFileLock] = self._file_locks_by_path.get(path)
        if file_lock is None:
            file_lock = CrossProcessFileLock(path=path)
            self._file_locks_by_path[path] = file_lock
        return file_lock
