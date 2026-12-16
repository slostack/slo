"""Filesystem-backed JSONL session history store (sub-spec 05.a §7).

One process owns one session writer. The store optimises for strict
append order, private file permissions, and atomic metadata rewrites
rather than cross-process coordination.

Layout::

    ~/.slo/sessions/history/<session_id>/
    ├── session.json      # SessionHistoryMetadataDAO, atomic temp+rename
    ├── events.jsonl      # SessionHistoryEventDAO per line, append-only
    └── transcript.md     # derived from events; not authoritative
"""

from __future__ import annotations

import asyncio
import errno
import json
import math
import os
import stat
from collections import deque
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Literal, Optional

from pydantic import ValidationError

from config.cfg import SLO_HOME as _CFG_SLO_HOME
from config.logger import log_warning
from src.auth.credential_resolver import CredentialResolver
from src.utils.tree_removal import remove_tree_without_following_links

from src.agents.slo_agent.compaction.compacter import CompactionResult
from src.agents.slo_agent.history.dao import (
    HISTORY_OBSERVATION_MAX_BYTES,
    HISTORY_OBSERVATION_MAX_EVENTS,
    HistoryObservationWindowDAO,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
    SessionHistoryMetadataDAO,
    SessionRole,
    SidebarSessionDAO,
)

# ``history`` owns persistence and accepts ``CompactionResult`` as a command
# value.  The reverse dependency does not exist: compaction only consumes
# history DAOs, so importing the result type here preserves a one-way graph.
# ``TokenEstimator`` remains lazy in ``_append_event_sync`` because it belongs
# to the compaction package and is only required when appending an unstamped event.

__all__ = [
    "FilesystemSessionHistoryStore",
    "HistoryCompactionRecoveryError",
    "normalize_session_name_key",
]


_DIR_MODE: int = 0o700
_FILE_MODE: int = 0o600
_COMPACTION_ARCHIVE_PREFIX: str = "events.pre-"
_EVENTS_FILE_NAME: str = "events.jsonl"
_SIDEBAR_METADATA_MAX_BYTES: int = 2 * 1024 * 1024
"""Largest ``session.json`` ``list_sidebar_sessions`` will read."""

SidebarScope = Literal["include", "omit"]
"""Whether a metadata listing keeps sidebar discussions (``include``, the default) or hides them."""
# Open failures that mean "no readable active log right now" rather than an I/O fault:
# missing file or directory, a non-directory component, or a refused symlink.
_OBSERVATION_UNAVAILABLE_ERRNOS: frozenset[int] = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP})


class HistoryCompactionRecoveryError(RuntimeError):
    """Report a failed compaction restore with deterministic recovery paths.

    Reader-side recovery can restore ``archive_path`` to ``active_path`` before
    parsing history, so callers must surface this error rather than treating a
    partial activation as successful.
    """

    def __init__(self, *, active_path: Path, archive_path: Path) -> None:
        """Capture the paths required for deterministic reader recovery.

        Args:
            active_path (Path): Missing or partially activated live event log.
            archive_path (Path): Preserved pre-transaction event log.
        """
        self.active_path: Path = active_path
        self.archive_path: Path = archive_path
        super().__init__("compaction restoration failed; " f"active={active_path}; archive={archive_path}")


def normalize_session_name_key(*, session_name: str) -> str:
    """Return the canonical lookup key for a session name.

    Args:
        session_name (str): User-facing session name.

    Returns:
        str: Lowercased, whitespace-normalized lookup key.

    Raises:
        ValueError: When the normalized name would be blank.
    """
    normalized: str = " ".join(session_name.strip().lower().split())
    if not normalized:
        raise ValueError("session name must not be blank")
    return normalized


def default_history_root() -> Path:
    """Return the default on-disk history root.

    Honours ``SLO_HOME`` for parity with the credential store and the
    distribution root resolved by the CLI.

    Returns:
        Path: Resolved absolute path of ``~/.slo/sessions/history``.
    """
    return (_CFG_SLO_HOME / "sessions" / "history").resolve()


class _ObservedEventsFile:
    """One descriptor-relative, no-follow view of a session's active ``events.jsonl``.

    Owns the root, session-directory and file descriptors for exactly one bounded
    observation read and closes all of them when its context exits. It never
    creates, renames or repairs anything, so missing logs stay missing.
    """

    def __init__(self, *, root_fd: int, session_id: str, session_fd: int, stream: BinaryIO) -> None:
        """Bind the already-opened descriptors of one observation read.

        Args:
            root_fd (int): Directory descriptor of the resolved history root.
            session_id (str): Single path component naming the session directory.
            session_fd (int): No-follow directory descriptor of the session directory.
            stream (BinaryIO): Unbuffered read-only stream over the regular events file.
        """
        self._root_fd: int = root_fd
        self._session_id: str = session_id
        self._session_fd: int = session_fd
        self.stream: BinaryIO = stream

    @classmethod
    @contextmanager
    def open(cls, *, root: Path, session_id: str) -> Iterator[Optional[_ObservedEventsFile]]:
        """Open the active log without following symlinks, yielding None when unreadable.

        WHAT: Opens root, session directory and events file relative to each other's
            descriptors, refusing symlinked components and non-regular files.
        WHO: Called by FilesystemSessionHistoryStore._load_observation_window_sync.
        WHEN: Once per bounded observation, after budgets and identity are validated.

        Args:
            root (Path): Resolved history root.
            session_id (str): Validated single-component session identity.

        Yields:
            Optional[_ObservedEventsFile]: The open view, or None for a missing,
                symlinked or non-regular source.

        Raises:
            OSError: An open failure other than missing/refused (for example EACCES).
        """
        with ExitStack() as descriptors:
            try:
                observed: Optional[_ObservedEventsFile] = cls._open_descriptors(
                    root=root,
                    session_id=session_id,
                    descriptors=descriptors,
                )
            except OSError as exc:
                observed = cls._refused_source(error=exc)
            yield observed

    @classmethod
    def _open_descriptors(
        cls,
        *,
        root: Path,
        session_id: str,
        descriptors: ExitStack,
    ) -> Optional[_ObservedEventsFile]:
        """Open the three descriptors, registering each for closing as soon as it exists.

        Args:
            root (Path): Resolved history root.
            session_id (str): Validated single-component session identity.
            descriptors (ExitStack): Owner that closes every opened descriptor.

        Returns:
            Optional[_ObservedEventsFile]: The open view, or None for a non-regular file.
        """
        root_fd: int = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        descriptors.callback(os.close, root_fd)
        session_fd: int = os.open(session_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        descriptors.callback(os.close, session_fd)
        # O_NONBLOCK keeps a planted FIFO from blocking the observation thread.
        file_fd: int = os.open(
            _EVENTS_FILE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=session_fd
        )
        descriptors.callback(os.close, file_fd)
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            return None
        return cls(
            root_fd=root_fd,
            session_id=session_id,
            session_fd=session_fd,
            stream=cls._stream_for(descriptor=file_fd),
        )

    @staticmethod
    def _stream_for(*, descriptor: int) -> BinaryIO:
        """Wrap the file descriptor in an unbuffered reader that does not own it.

        Unbuffered so each ``read(n)`` is one bounded read of at most ``n`` bytes.

        Args:
            descriptor (int): Regular-file descriptor closed by the ExitStack owner.

        Returns:
            BinaryIO: Raw binary reader over ``descriptor``.
        """
        return os.fdopen(descriptor, "rb", buffering=0, closefd=False)

    @staticmethod
    def _refused_source(*, error: OSError) -> None:
        """Translate a missing or refused open into "no source"; re-raise real I/O faults.

        Args:
            error (OSError): Failure raised while opening a descriptor.

        Raises:
            OSError: When the failure is not a missing, non-directory or symlink refusal.
        """
        if error.errno not in _OBSERVATION_UNAVAILABLE_ERRNOS:
            raise error
        return None

    def path_matches(self) -> bool:
        """Report whether the session path still names the descriptors that were read.

        WHAT: Compares no-follow lstat device/inode of the session directory and
            events file with the open descriptors, so a replaced or re-pointed path
            is detected even though the open descriptor itself never changed.
        WHO: Called by FilesystemSessionHistoryStore after the bounded read.
        WHEN: Once per observation, before any record is decoded.

        Returns:
            bool: True when both path components still name the opened objects.
        """
        try:
            file_now: os.stat_result = os.stat(
                _EVENTS_FILE_NAME, dir_fd=self._session_fd, follow_symlinks=False
            )
            session_now: os.stat_result = os.stat(
                self._session_id, dir_fd=self._root_fd, follow_symlinks=False
            )
        except OSError:
            return False
        return self._same_object(
            path_status=file_now, opened_status=os.fstat(self.stream.fileno())
        ) and self._same_object(path_status=session_now, opened_status=os.fstat(self._session_fd))

    @staticmethod
    def _same_object(*, path_status: os.stat_result, opened_status: os.stat_result) -> bool:
        """Return True when a path lstat and a descriptor fstat describe one object.

        Args:
            path_status (os.stat_result): No-follow status of the path component.
            opened_status (os.stat_result): Status of the open descriptor.

        Returns:
            bool: Whether device and inode match.
        """
        return (path_status.st_dev, path_status.st_ino) == (opened_status.st_dev, opened_status.st_ino)


class FilesystemSessionHistoryStore:
    """Append-only JSONL history store rooted at ``~/.slo/sessions/history``.

    The public surface stays async-friendly because the TUI and agent
    streaming path run on the main event loop. The actual filesystem IO
    is offloaded via ``asyncio.to_thread`` so fsync-heavy history writes
    cannot stall Textual rendering while a prompt is in flight.
    """

    def __init__(
        self, *, root: Optional[Path] = None, metadata_writer: Optional[Callable[..., None]] = None
    ) -> None:
        """Default to ``~/.slo/sessions/history``; override for tests.

        Args:
            root (Optional[Path]): Override root directory.
            metadata_writer: Atomic file writer; defaults to the filesystem implementation.
        """
        self._root: Path = (root or default_history_root()).expanduser().resolve()
        self._lock: asyncio.Lock = asyncio.Lock()
        self._metadata_writer = metadata_writer or self.write_metadata_file
        self._settings_appends: set[asyncio.Task[SessionHistoryEventDAO]] = set()

    @property
    def root(self) -> Path:
        """Resolved absolute history root. Read-only.

        Returns:
            Path: The history root.
        """
        return self._root

    # ---- Public surface ---------------------------------------------------

    async def ensure_session(
        self,
        *,
        session_id: str,
        workdir: Path,
        model_name: Optional[str],
        workspace_file: Optional[Path] = None,
        parent_session_id: Optional[str] = None,
        session_role: SessionRole = "primary",
        sidebar: Optional[SidebarSessionDAO] = None,
    ) -> SessionHistoryMetadataDAO:
        """Create the per-session directory and metadata file if needed.

        Idempotent: when the session already exists the persisted
        metadata is returned unchanged, so a resume keeps the lineage
        written at creation (113.a.2.12).

        Args:
            session_id (str): The session identifier.
            workdir (Path): Workdir captured at session creation.
            model_name (Optional[str]): Active model name.
            workspace_file (Optional[Path]): Optional workspace file to persist
                for resume-time context reconstruction.
            parent_session_id (Optional[str]): Canonical UUID of the launching
                session, or None. Persisted only when the metadata is created.
            session_role (SessionRole): Who launched the session. Defaults to
                ``primary``. Persisted only when the metadata is created.
            sidebar (Optional[SidebarSessionDAO]): Sidebar-discussion facts (118.a.2).
                Persisted only when the metadata is created.

        Returns:
            SessionHistoryMetadataDAO: The persisted (or newly created)
                metadata record.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._ensure_session_sync,
                session_id=session_id,
                workdir=workdir,
                model_name=model_name,
                workspace_file=workspace_file,
                parent_session_id=parent_session_id,
                session_role=session_role,
                sidebar=sidebar,
            )

    async def read_metadata(self, *, session_id: str) -> SessionHistoryMetadataDAO:
        """Return the persisted metadata for ``session_id``.

        Args:
            session_id (str): The session identifier.

        Returns:
            SessionHistoryMetadataDAO: Parsed metadata.

        Raises:
            FileNotFoundError: When the session has not been ensured.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._read_metadata_sync,
                session_id=session_id,
            )

    async def list_session_metadata(
        self, *, limit: int, sidebar_scope: SidebarScope = "include"
    ) -> list[SessionHistoryMetadataDAO]:
        """Return the metadata of the most recently updated sessions, newest first.

        WHAT: Reads every ``session.json`` under the history root, skips a file that is missing,
            unreadable or invalid (logged, never repaired), sorts by ``updated_at`` and keeps at
            most ``limit`` records. One bad file never hides the other sessions.
        WHO: LiveSessionFinder.list_sessions builds the desktop sidebar from it. Use read_metadata
            for one session; resolve_session_reference keeps its strict loader.
        WHEN: On demand. Each call rescans the root, so a session created since the last call is included.

        Args:
            limit (int): Maximum number of records to return. Must be at least 1.
            sidebar_scope (SidebarScope): ``include`` (default) keeps sidebar discussions, as before;
                ``omit`` hides them before the limit applies (118.a.2).

        Returns:
            list[SessionHistoryMetadataDAO]: At most ``limit`` records, newest ``updated_at`` first.

        Raises:
            ValueError: When ``limit`` is less than 1.
        """
        if limit < 1:
            raise ValueError("limit must be a positive integer")
        async with self._lock:
            return await asyncio.to_thread(
                self._list_session_metadata_sync,
                limit=limit,
                sidebar_scope=sidebar_scope,
            )

    async def list_sidebar_sessions(self, *, parent_session_id: str) -> tuple[SessionHistoryMetadataDAO, ...]:
        """Return the sidebar discussions whose parent is exactly ``parent_session_id``.

        WHAT: Reads each ``session.json`` once, never following a symlink, refusing a file over
            2 MiB, and never writes. An unreadable or non-sidebar record is skipped.
        WHO: The sidebar owner lists a primary's ``[Sidebar]`` rows with it.
        WHEN: Once per mount, and on demand.

        Args:
            parent_session_id (str): The primary session's identifier, matched exactly.

        Returns:
            tuple[SessionHistoryMetadataDAO, ...]: Sidebar records, oldest ``created_at`` first.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._list_sidebar_sessions_sync,
                parent_session_id=parent_session_id,
            )

    async def finalize_sidebar_session(
        self,
        *,
        session_id: str,
        parent_session_id: str,
        status: Literal["completed", "failed"],
    ) -> SessionHistoryMetadataDAO:
        """Move one sidebar from ``open`` to a terminal status, atomically.

        Args:
            session_id (str): The sidebar session.
            parent_session_id (str): The parent the record must name.
            status (Literal["completed", "failed"]): The terminal status to store.

        Returns:
            SessionHistoryMetadataDAO: The stored record. When the identical terminal status is
                already stored, nothing is written.

        Raises:
            ValueError: When the session is not a sidebar of that parent, or holds another terminal status.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._finalize_sidebar_session_sync,
                session_id=session_id,
                parent_session_id=parent_session_id,
                status=status,
            )

    async def write_metadata(self, *, metadata: SessionHistoryMetadataDAO) -> None:
        """Overwrite the metadata file atomically.

        Args:
            metadata (SessionHistoryMetadataDAO): The metadata to persist.
        """
        async with self._lock:
            await asyncio.to_thread(
                self._write_metadata_sync,
                metadata=metadata,
            )

    async def update_metadata_model_name(
        self,
        *,
        session_id: str,
        model_name: str,
    ) -> None:
        """Update ``session.json``'s ``model_name`` and bump ``updated_at``.

        Reads the current metadata, sets the (routed) model name, bumps the
        update timestamp, and atomically rewrites the file. Used by the session
        to keep persisted identity truthful as the pool routes between members.

        Args:
            session_id (str): The session whose metadata to update.
            model_name (str): The routed model name to persist.
        """
        async with self._lock:
            await asyncio.to_thread(
                self._update_metadata_model_name_sync,
                session_id=session_id,
                model_name=model_name,
            )

    async def update_session_metadata(
        self,
        *,
        session_id: str,
        topic_name: Optional[str] = None,
    ) -> None:
        """Update optional ``session.json`` fields and bump ``updated_at``.

        Only the fields passed (not ``None``) change; the read-modify-write runs
        under the store lock so it cannot lose a concurrent metadata write.

        Args:
            session_id (str): The session whose metadata to update.
            topic_name (Optional[str]): Generated topic to persist (113.a.2.7).
        """
        async with self._lock:
            await asyncio.to_thread(
                self._update_session_metadata_sync,
                session_id=session_id,
                topic_name=topic_name,
            )

    async def append_event(
        self,
        *,
        event: SessionHistoryEventDAO,
    ) -> SessionHistoryEventDAO:
        """Append one canonical event and bump metadata sequence.

        The store assigns the event's ``sequence`` based on the current
        ``latest_sequence`` in metadata. Callers do not need to set it.
        Settings changes reconcile their nonempty ``request_id`` against durable
        events and repair metadata before returning an existing event. Their
        worker retains the store lock after caller cancellation until filesystem
        I/O finishes; cancellation itself still propagates immediately. This is
        single-store writer ordering, not a filesystem timeout or cross-process
        lock. Other event kinds retain their existing append semantics.

        Args:
            event (SessionHistoryEventDAO): The canonical event. Its
                ``session_id`` must already match an ensured session.

        Returns:
            SessionHistoryEventDAO: The event as persisted, with the
                store-assigned ``sequence``.

        Raises:
            FileNotFoundError: When the session was never ensured.
        """
        if event.kind == "session_settings_changed":
            # The task, not its cancellable caller, owns the lock through thread
            # completion. A retry queues behind it before reconciling the file.
            operation: asyncio.Task[SessionHistoryEventDAO] = asyncio.create_task(
                self._append_settings_event(event=event)
            )
            self._settings_appends.add(operation)
            operation.add_done_callback(self._retire_settings_append)
            return await asyncio.shield(operation)
        async with self._lock:
            return await asyncio.to_thread(
                self._append_event_sync,
                event=event,
            )

    async def _append_settings_event(self, *, event: SessionHistoryEventDAO) -> SessionHistoryEventDAO:
        """Own a settings append until its filesystem worker has finished."""
        async with self._lock:
            return await asyncio.to_thread(self._append_event_sync, event=event)

    def _retire_settings_append(self, operation: asyncio.Task[SessionHistoryEventDAO]) -> None:
        """Release completed ownership and observe errors after caller cancellation.

        Failed writes remain retryable by durable request identity, not this task.
        """
        self._settings_appends.discard(operation)
        if not operation.cancelled():
            operation.exception()

    async def load_events(
        self,
        *,
        session_id: str,
    ) -> list[SessionHistoryEventDAO]:
        """Load and validate every event for ``session_id``.

        Args:
            session_id (str): The session identifier.

        Returns:
            list[SessionHistoryEventDAO]: Events in append order
                (sorted by ``sequence`` defensively).
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._load_events_sync,
                session_id=session_id,
            )

    async def find_first_user_message_text(self, *, session_id: str, max_bytes: int) -> Optional[str]:
        """Read the first user message from the bounded active log without taking the writer lock.

        Args:
            session_id (str): The session whose active log is read.
            max_bytes (int): Upper bound on bytes read from the start of the log.

        Returns:
            Optional[str]: The first user message text, or None when absent or the log cannot be read safely.

        Raises:
            ValueError: The session id is invalid or max_bytes is not positive.
        """
        self._validate_observation_identity(session_id=session_id)
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        return await asyncio.to_thread(
            self._find_first_user_message_text_sync, session_id=session_id, max_bytes=max_bytes
        )

    def _find_first_user_message_text_sync(self, *, session_id: str, max_bytes: int) -> Optional[str]:
        """Read complete JSONL records from the beginning of the no-follow active log."""
        try:
            with _ObservedEventsFile.open(root=self.root, session_id=session_id) as observed:
                if observed is None:
                    return None
                data = observed.stream.read(max_bytes)
                if not observed.path_matches():
                    return None
        except OSError:
            return None
        for line in data.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                continue
            try:
                event = SessionHistoryEventDAO.model_validate_json(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if event.kind == "user_message" and event.payload.content:
                return event.payload.content
        return None

    async def load_observation_window(
        self,
        *,
        session_id: str,
        max_bytes: int = HISTORY_OBSERVATION_MAX_BYTES,
        max_events: int = HISTORY_OBSERVATION_MAX_EVENTS,
    ) -> HistoryObservationWindowDAO:
        """Read a bounded public-observation input without repairing history.

        WHAT: Reads one bounded suffix of the active log through no-follow
            descriptors, decodes only complete LF records with the canonical event
            contract, and reports omission explicitly. Never loads the whole log,
            never runs compaction recovery and never takes the writer lock.
        WHO: Called by WorkflowVisualizerLoader for progress, never by inference replay.
        WHEN: On each progress poll; inference replay, compaction and full export
            keep using ``load_events``.

        Args:
            session_id (str): Validated session under this store's configured root.
            max_bytes (int): Positive byte budget, at most 2,097,152.
            max_events (int): Positive event budget, at most 2,000.

        Returns:
            HistoryObservationWindowDAO: A bounded suffix with explicit omission state.

        Raises:
            ValueError: Invalid identity or bounds.
            OSError: Read failure; the loader translates it to a safe stale view.
        """
        self._validate_observation_limits(max_bytes=max_bytes, max_events=max_events)
        self._validate_observation_identity(session_id=session_id)
        return await asyncio.to_thread(
            self._load_observation_window_sync,
            session_id=session_id,
            max_bytes=max_bytes,
            max_events=max_events,
        )

    async def observation_stamp(self, *, session_id: str) -> Optional[str]:
        """Return ``dev:ino:size:mtime_ns`` of the active events file, or None when it is absent.

        WHAT: A cheap no-follow ``os.stat`` of the session directory and its events file, run in a
            worker thread. Equal stamps mean the file was neither appended to nor replaced, so a
            follow tick may skip ``load_observation_window`` (114 §5.3, decision D15). The stamp is
            only a change hint: the window read keeps all of its own safety checks.
        WHO: SessionHistoryReader.follow, once per tick.
        WHEN: Before each follow tick decides whether to read the window.

        Args:
            session_id (str): Validated session under this store's configured root.

        Returns:
            Optional[str]: The stamp, or None for a missing, symlinked or non-regular source.

        Raises:
            ValueError: Invalid identity.
            OSError: A stat failure other than missing/refused (for example EACCES).
        """
        self._validate_observation_identity(session_id=session_id)
        return await asyncio.to_thread(self._observation_stamp_sync, session_id=session_id)

    def _observation_stamp_sync(self, *, session_id: str) -> Optional[str]:
        """Stat the session directory and events file without following symlinks.

        Args:
            session_id (str): Validated single-component session identity.

        Returns:
            Optional[str]: ``dev:ino:size:mtime_ns``, or None when there is no regular log to read.
        """
        try:
            session_status: os.stat_result = os.stat(
                self._session_dir(session_id=session_id), follow_symlinks=False
            )
            file_status: os.stat_result = os.stat(
                self._events_path(session_id=session_id), follow_symlinks=False
            )
        except OSError as exc:
            if exc.errno not in _OBSERVATION_UNAVAILABLE_ERRNOS:
                raise
            return None
        if not (stat.S_ISDIR(session_status.st_mode) and stat.S_ISREG(file_status.st_mode)):
            return None
        return f"{file_status.st_dev}:{file_status.st_ino}:{file_status.st_size}:{file_status.st_mtime_ns}"

    async def session_exists(self, *, session_id: str) -> bool:
        """Return ``True`` iff the session directory and metadata exist.

        Args:
            session_id (str): The session identifier.

        Returns:
            bool: ``True`` when the session has been ensured before.
        """
        return await asyncio.to_thread(
            self._metadata_path(session_id=session_id).exists,
        )

    async def rebuild_transcript(
        self,
        *,
        session_id: str,
        markdown: str,
    ) -> Path:
        """Write a derived ``transcript.md`` for ``session_id``.

        The transcript is a presentation artifact. It is rewritten on
        demand from canonical events by the caller (a transcript
        projector); the store only persists the bytes.

        Args:
            session_id (str): The session identifier.
            markdown (str): Pre-rendered markdown body.

        Returns:
            Path: The transcript file path.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._rebuild_transcript_sync,
                session_id=session_id,
                markdown=markdown,
            )

    async def resolve_session_reference(self, *, reference: str) -> str:
        """Resolve a session id or unique session name to ``session_id``.

        Resolution order is intentional:

        1. exact ``session_id`` match,
        2. normalized ``session_name_key`` match.

        Args:
            reference (str): Operator-provided resume reference.

        Returns:
            str: Resolved canonical ``session_id``.

        Raises:
            ValueError: When the reference cannot be resolved.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._resolve_session_reference_sync,
                reference=reference,
            )

    async def rename_session(
        self,
        *,
        session_id: str,
        session_name: str,
    ) -> SessionHistoryMetadataDAO:
        """Persist a human-readable session name for an existing session.

        Args:
            session_id (str): Session whose metadata should be updated.
            session_name (str): User-facing human-readable session name.

        Returns:
            SessionHistoryMetadataDAO: Persisted updated metadata.

        Raises:
            ValueError: When the normalized name is blank or conflicts with
                another session's normalized name.
            FileNotFoundError: When the session metadata does not exist.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._rename_session_sync,
                session_id=session_id,
                session_name=session_name,
            )

    async def compact_to_boundary(
        self,
        *,
        session_id: str,
        events: list[SessionHistoryEventDAO],
        result: CompactionResult,
        turn_id: str,
    ) -> SessionHistoryEventDAO:
        """Atomically replace active history with a retained tail and summary.

        The command writes the candidate active log before moving the old log to
        its archive and only advances metadata after the new active file is in
        place. A normal write failure leaves the active log and metadata intact.

        Args:
            session_id (str): Session whose history is compacted.
            events (list[SessionHistoryEventDAO]): Validated pre-compaction events.
            result (CompactionResult): Summary and retain-boundary result.
            turn_id (str): Fresh or active turn id recorded on the summary.

        Returns:
            SessionHistoryEventDAO: The activated summary with its assigned sequence.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._compact_to_boundary_sync,
                session_id=session_id,
                events=events,
                result=result,
                turn_id=turn_id,
            )

    async def append_compaction_summary(
        self,
        *,
        session_id: str,
        summary: str,
        first_kept_entry_id: str,
        cut_point_entry_id: str,
        tokens_before: int,
        tokens_after: int,
    ) -> SessionHistoryEventDAO:
        """Append a compaction_summary event to the session's event log.

        Constructs a ``SessionHistoryEventDAO`` with ``kind='compaction_summary'``,
        places the LLM-generated summary in ``payload.content``, pre-stamps
        ``payload.token_usage``, and records compaction bookkeeping in
        ``payload.metadata``. Delegates to ``append_event`` for sequencing,
        locking, and fsync — no separate lock acquisition needed here.

        Args:
            session_id (str): The session to append to.
            summary (str): LLM-generated summary of the compacted portion.
            first_kept_entry_id (str): ``event_id`` of the first event in
                the retained tail (the oldest event that is NOT compacted).
            cut_point_entry_id (str): ``event_id`` of the last event that
                was included in the compacted portion.
            tokens_before (int): Estimated token count of the compacted events.
            tokens_after (int): Estimated token count of the summary text.

        Returns:
            SessionHistoryEventDAO: The persisted compaction_summary event,
                carrying its store-assigned ``sequence``.
        """
        event: SessionHistoryEventDAO = SessionHistoryEventDAO(
            session_id=session_id,
            kind="compaction_summary",
            payload=SessionHistoryEventPayloadDAO(
                content=summary,
                token_usage=math.ceil(len(summary) / 4),
                metadata={
                    "first_kept_entry_id": first_kept_entry_id,
                    "cut_point_entry_id": cut_point_entry_id,
                    "tokens_before": tokens_before,
                    "tokens_after": tokens_after,
                },
            ),
        )
        return await self.append_event(event=event)

    async def truncate_to_compaction_boundary(
        self,
        *,
        session_id: str,
        events: list[SessionHistoryEventDAO],
        first_kept_entry_id: str,
        summary_event: SessionHistoryEventDAO,
    ) -> None:
        """Rewrite events.jsonl to the retained tail plus the compaction summary.

        After compaction, ``CompactionChecker.should_compact`` sums only the
        active events because the accumulated pre-compaction history is no
        longer in the file.  The pre-compaction file is preserved as an audit
        archive under ``events.pre-<YYYYMMDDTHHMMSSZ>.jsonl`` in the same
        session directory.

        Atomic protocol (POSIX rename semantics):

        1. Write the new event list to ``events.jsonl.tmp`` and fsync.
        2. Rename ``events.jsonl`` → ``events.pre-<ts>.jsonl`` (archive).
        3. Rename ``events.jsonl.tmp`` → ``events.jsonl`` (activate).

        The entire operation runs under ``self._lock`` via
        ``asyncio.to_thread``, keeping it consistent with all other store
        mutations.

        Args:
            session_id (str): Session whose ``events.jsonl`` will be rewritten.
            events (list[SessionHistoryEventDAO]): The pre-compaction event list
                in sequence order, as passed to ``Compacter.compact()``.
            first_kept_entry_id (str): ``event_id`` of the first retained event
                from ``CompactionResult.first_kept_entry_id``.
            summary_event (SessionHistoryEventDAO): The ``compaction_summary``
                event returned by ``CompactedSessionUpdater.update()``, with its
                store-assigned sequence number.

        Raises:
            FileNotFoundError: When ``events.jsonl`` does not exist for the session.
            ValueError: When ``first_kept_entry_id`` does not resolve to any event
                in ``events``.
        """
        async with self._lock:
            await asyncio.to_thread(
                self._truncate_to_compaction_boundary_sync,
                session_id=session_id,
                events=events,
                first_kept_entry_id=first_kept_entry_id,
                summary_event=summary_event,
            )

    async def delete_session(self, *, session_id: str) -> None:
        """Remove one session's whole directory, never following a symlink.

        WHAT: Removes ``<root>/<session_id>/`` and everything in it (metadata, events, transcript,
            lease, workflow and legacy ``children/`` files). A missing directory is a no-op. A
            symlink planted inside the tree is unlinked, never traversed.
        WHO: The desktop SessionDeleter, after it has refused running sessions; this store is the
            one owner of the per-session directory layout.
        WHEN: Once per deleted session. The store does not check liveness.

        Args:
            session_id (str): Session identity; must be exactly one safe path component.

        Raises:
            ValueError: When the identity is empty, a dot component, or contains a separator.
            OSError: When the session path is a symlink or not a directory; nothing is removed.
        """
        self._validate_observation_identity(session_id=session_id)
        session_dir: Path = self._session_dir(session_id=session_id)
        if not os.path.lexists(session_dir):
            return
        await asyncio.to_thread(remove_tree_without_following_links, root=session_dir)

    # ---- Path helpers -----------------------------------------------------

    def _session_dir(self, *, session_id: str) -> Path:
        """Return the per-session directory path."""
        return self._root / session_id

    def _events_path(self, *, session_id: str) -> Path:
        """Return the per-session ``events.jsonl`` path."""
        return self._session_dir(session_id=session_id) / "events.jsonl"

    def _metadata_path(self, *, session_id: str) -> Path:
        """Return the per-session ``session.json`` path."""
        return self._session_dir(session_id=session_id) / "session.json"

    def _transcript_path(self, *, session_id: str) -> Path:
        """Return the per-session ``transcript.md`` path."""
        return self._session_dir(session_id=session_id) / "transcript.md"

    # ---- Private IO -------------------------------------------------------

    def _ensure_session_sync(
        self,
        *,
        session_id: str,
        workdir: Path,
        model_name: Optional[str],
        workspace_file: Optional[Path],
        parent_session_id: Optional[str],
        session_role: SessionRole,
        sidebar: Optional[SidebarSessionDAO] = None,
    ) -> SessionHistoryMetadataDAO:
        """Synchronously ensure the per-session directory + metadata.

        The lineage arguments are written only into a newly created ``session.json``.
        """
        self._ensure_root()
        session_dir: Path = self._session_dir(session_id=session_id)
        self._ensure_session_dir(path=session_dir)
        metadata_path: Path = self._metadata_path(session_id=session_id)
        if metadata_path.exists():
            return self._read_metadata_sync(session_id=session_id)
        metadata: SessionHistoryMetadataDAO = SessionHistoryMetadataDAO(
            session_id=session_id,
            workdir=workdir,
            model_name=model_name,
            workspace_file=workspace_file,
            parent_session_id=parent_session_id,
            session_role=session_role,
            sidebar=sidebar,
        )
        self._write_metadata_sync(metadata=metadata)
        events_path: Path = self._events_path(session_id=session_id)
        if not events_path.exists():
            events_path.touch()
            events_path.chmod(_FILE_MODE)
        return metadata

    def _append_event_sync(
        self,
        *,
        event: SessionHistoryEventDAO,
    ) -> SessionHistoryEventDAO:
        """Synchronously append one event, stamp token_usage, and rewrite metadata.

        Reads the current metadata to derive the next sequence number, stamps
        token_usage via TokenEstimator when the caller has not pre-set it,
        fsyncs the new JSONL line, then atomically rewrites session.json.

        Args:
            event (SessionHistoryEventDAO): The event to persist. Its
                ``session_id`` must match an already-ensured session.

        Returns:
            SessionHistoryEventDAO: The event as persisted, carrying the
                store-assigned ``sequence`` and a non-None ``token_usage``.

        Raises:
            FileNotFoundError: When the session was never ensured.
        """
        metadata: SessionHistoryMetadataDAO = self._read_metadata_sync(
            session_id=event.session_id,
        )
        if event.kind == "session_settings_changed":
            events: list[SessionHistoryEventDAO] = self._load_events_sync(session_id=event.session_id)
            metadata.latest_sequence = max(
                [metadata.latest_sequence, *(stored.sequence for stored in events)]
            )
            request_id = event.payload.metadata.get("request_id")
            for stored in events:
                if (
                    request_id
                    and stored.kind == "session_settings_changed"
                    and stored.payload.metadata.get("request_id") == request_id
                ):
                    # A durable line may precede a failed metadata replacement.
                    # Repair that projection before acknowledging the retry.
                    metadata.updated_at = datetime.now(timezone.utc)
                    self._write_metadata_sync(metadata=metadata)
                    return stored
        next_sequence: int = metadata.latest_sequence + 1
        stamped: SessionHistoryEventDAO = event.model_copy(
            update={"sequence": next_sequence},
        )

        if stamped.payload.token_usage is None:
            from src.agents.slo_agent.compaction.token_estimator import TokenEstimator

            estimated: int = TokenEstimator.estimate(event=stamped)
            stamped = stamped.model_copy(
                update={
                    "payload": stamped.payload.model_copy(
                        update={"token_usage": estimated},
                    )
                }
            )

        self._append_event_line(event=stamped)
        metadata.latest_sequence = next_sequence
        metadata.updated_at = datetime.now(timezone.utc)
        if stamped.kind == "run_completed" and stamped.turn_id is not None:
            metadata.last_completed_turn_id = stamped.turn_id
        self._write_metadata_sync(metadata=metadata)
        return stamped

    def _load_events_sync(
        self,
        *,
        session_id: str,
    ) -> list[SessionHistoryEventDAO]:
        """Synchronously recover an interrupted archive then validate events.

        Args:
            session_id (str): Session whose active history is read.

        Returns:
            list[SessionHistoryEventDAO]: Validated active events in sequence order.
        """
        events_path: Path = self._events_path(session_id=session_id)
        self._recover_compaction_archive_if_needed(active_path=events_path)
        if not events_path.exists():
            return []
        raw_text: str = events_path.read_text(encoding="utf-8")
        events: list[SessionHistoryEventDAO] = []
        for raw_line in raw_text.split("\n"):
            # JSONL is newline-delimited on literal LF bytes only. Do not use
            # ``splitlines()`` here: tool output can legitimately contain
            # Unicode line-separator characters like U+0085 inside a JSON
            # string value (for example when the ``read`` tool is pointed at a
            # binary file). ``splitlines()`` would split a valid JSON record in
            # the middle of that string and make the session unreadable.
            stripped: str = raw_line.rstrip("\r")
            if not stripped.strip():
                continue
            events.append(SessionHistoryEventDAO.model_validate(json.loads(stripped)))
        events.sort(key=lambda e: e.sequence)
        return events

    @staticmethod
    def _validate_observation_limits(*, max_bytes: int, max_events: int) -> None:
        """Reject observation budgets that are not positive integers within the caps.

        Args:
            max_bytes (int): Requested byte budget.
            max_events (int): Requested event budget.

        Raises:
            ValueError: When either budget is boolean, nonpositive or above its cap.
        """
        for budget, cap in (
            (max_bytes, HISTORY_OBSERVATION_MAX_BYTES),
            (max_events, HISTORY_OBSERVATION_MAX_EVENTS),
        ):
            if isinstance(budget, bool) or not isinstance(budget, int) or not 0 < budget <= cap:
                raise ValueError("observation budget must be a positive integer within its limit")

    @staticmethod
    def _validate_observation_identity(*, session_id: str) -> None:
        """Require the session identity to be exactly one safe path component.

        Args:
            session_id (str): Requested session identity.

        Raises:
            ValueError: When the identity is empty, a dot component, or contains a
                separator or NUL byte.
        """
        unsafe: bool = session_id in {"", ".", ".."} or any(
            mark in session_id for mark in ("/", "\\", "\x00")
        )
        if unsafe:
            raise ValueError("session_id must be a single safe path component")

    def _load_observation_window_sync(
        self,
        *,
        session_id: str,
        max_bytes: int,
        max_events: int,
    ) -> HistoryObservationWindowDAO:
        """Observe one file generation of the active log; never calls ``_load_events_sync``.

        Args:
            session_id (str): Validated session identity.
            max_bytes (int): Validated byte budget.
            max_events (int): Validated event budget.

        Returns:
            HistoryObservationWindowDAO: Bounded window, or unavailable for a missing,
                refused or changing source.
        """
        with _ObservedEventsFile.open(root=self._root, session_id=session_id) as observed:
            if observed is None:
                log_warning(
                    msg="history_observation_unavailable", session_id=session_id, reason="source_absent"
                )
                return HistoryObservationWindowDAO.unavailable()
            return self._observe_window(
                observed=observed,
                session_id=session_id,
                max_bytes=max_bytes,
                max_events=max_events,
            )

    @classmethod
    def _observe_window(
        cls,
        *,
        observed: _ObservedEventsFile,
        session_id: str,
        max_bytes: int,
        max_events: int,
    ) -> HistoryObservationWindowDAO:
        """Read the bounded suffix and decode it only when one generation was observed.

        Args:
            observed (_ObservedEventsFile): Open no-follow view of the active log.
            session_id (str): Session identity for diagnostics.
            max_bytes (int): Validated byte budget.
            max_events (int): Validated event budget.

        Returns:
            HistoryObservationWindowDAO: Empty, available or unavailable window.
        """
        complete, revision, omitted, stable = cls._read_observation_bytes(
            stream=observed.stream, max_bytes=max_bytes
        )
        if not (stable and observed.path_matches()):
            log_warning(msg="history_observation_unavailable", session_id=session_id, reason="source_changed")
            return HistoryObservationWindowDAO.unavailable()
        if not complete and not omitted:
            return HistoryObservationWindowDAO(
                events=(), revision=revision, truncated=False, availability="empty"
            )
        return cls._decode_observation_window(
            complete=complete,
            revision=revision,
            omitted=omitted,
            session_id=session_id,
            max_events=max_events,
        )

    @classmethod
    def _read_observation_bytes(cls, *, stream: BinaryIO, max_bytes: int) -> tuple[bytes, str, bool, bool]:
        """Capture one bounded suffix for the store's observation reader.

        Args:
            stream (BinaryIO): Read-only regular descriptor owned by the caller.
            max_bytes (int): Previously validated positive byte budget.

        Returns:
            tuple[bytes, str, bool, bool]: Complete-line bytes, revision, omission,
                and whether descriptor evidence stayed stable during this read.
        """
        before: os.stat_result = os.fstat(stream.fileno())
        start: int = max(0, before.st_size - max_bytes)
        stream.seek(start)
        raw: bytes = stream.read(before.st_size - start)
        after: os.stat_result = os.fstat(stream.fileno())
        identity: tuple[int, int, int, int] = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        )
        current: tuple[int, int, int, int] = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        revision: str = ":".join(str(value) for value in (*identity, start))
        complete, omitted = cls._complete_observation_lines(raw=raw, start=start)
        return complete, revision, omitted, identity == current

    @classmethod
    def _complete_observation_lines(cls, *, raw: bytes, start: int) -> tuple[bytes, bool]:
        """Exclude partial records before the observation decoder sees any bytes.

        A positive start always discards through the first LF, even when the offset
        landed on a record boundary: conservative omission beats parsing a fragment.

        Args:
            raw (bytes): At most the configured read budget.
            start (int): Absolute offset; positive offsets omit the leading record.

        Returns:
            tuple[bytes, bool]: Complete LF-delimited bytes and omission flag.
        """
        omitted: bool = start > 0
        if start > 0:
            boundary: int = raw.find(b"\n")
            raw = raw[boundary + 1 :] if boundary >= 0 else b""
        end: int = raw.rfind(b"\n")
        if end != len(raw) - 1:
            omitted = True
        return raw[: end + 1], omitted

    @classmethod
    def _decode_observation_window(
        cls,
        *,
        complete: bytes,
        revision: str,
        omitted: bool,
        session_id: str,
        max_events: int,
    ) -> HistoryObservationWindowDAO:
        """Validate complete records and keep only the latest ``max_events`` of them.

        Args:
            complete (bytes): LF-delimited complete records from one bounded read.
            revision (str): Generation revision of the read.
            omitted (bool): Whether bytes were already discarded at the edges.
            session_id (str): Session identity for diagnostics.
            max_events (int): Validated event budget.

        Returns:
            HistoryObservationWindowDAO: Available window in ascending sequence order.
        """
        retained: deque[SessionHistoryEventDAO] = deque(maxlen=max_events)
        valid_count: int = 0
        invalid_count: int = 0
        for event in cls._iter_observation_records(complete=complete):
            if event is None:
                invalid_count += 1
                continue
            valid_count += 1
            retained.append(event)
        if invalid_count:
            log_warning(
                msg="history_observation_records_skipped",
                session_id=session_id,
                reason="invalid_record",
                count=invalid_count,
            )
        return HistoryObservationWindowDAO(
            events=tuple(sorted(retained, key=lambda event: event.sequence)),
            revision=revision,
            truncated=omitted or invalid_count > 0 or valid_count > len(retained),
            availability="available",
        )

    @classmethod
    def _iter_observation_records(cls, *, complete: bytes) -> Iterator[Optional[SessionHistoryEventDAO]]:
        """Yield each non-blank complete record decoded, or None when it is invalid.

        Splits on literal LF bytes only, like ``_load_events_sync``: Unicode line
        separators inside JSON strings are record content, not boundaries.

        Args:
            complete (bytes): LF-delimited complete records.

        Yields:
            Optional[SessionHistoryEventDAO]: The validated event, or None.
        """
        for record in complete.split(b"\n"):
            stripped: bytes = record.rstrip(b"\r")
            if stripped.strip():
                yield cls._decode_observation_record(record=stripped)

    @staticmethod
    def _decode_observation_record(*, record: bytes) -> Optional[SessionHistoryEventDAO]:
        """Decode one record with the canonical event contract, never logging its bytes.

        Args:
            record (bytes): One complete JSONL record without its LF.

        Returns:
            Optional[SessionHistoryEventDAO]: The event, or None for invalid UTF-8,
                JSON or schema.
        """
        try:
            return SessionHistoryEventDAO.model_validate(json.loads(record.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError, ValidationError):
            return None

    def _rebuild_transcript_sync(
        self,
        *,
        session_id: str,
        markdown: str,
    ) -> Path:
        """Synchronously rewrite the derived transcript markdown."""
        path: Path = self._transcript_path(session_id=session_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        tmp: Path = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(CredentialResolver.redact_openrouter_text(text=markdown), encoding="utf-8")
        tmp.chmod(_FILE_MODE)
        tmp.replace(path)
        return path

    def _iter_metadata_paths(self) -> list[Path]:
        """Return every persisted ``session.json`` path under the root.

        Returns:
            list[Path]: Sorted metadata paths for all known sessions.
        """
        if not self._root.exists():
            return []
        return sorted(
            path / "session.json"
            for path in self._root.iterdir()
            if path.is_dir() and (path / "session.json").is_file()
        )

    def _load_all_metadata_sync(self) -> list[SessionHistoryMetadataDAO]:
        """Load every persisted metadata record under the history root.

        Returns:
            list[SessionHistoryMetadataDAO]: Parsed metadata records.
        """
        return [self._read_metadata_file_sync(path=path) for path in self._iter_metadata_paths()]

    def _list_session_metadata_sync(
        self, *, limit: int, sidebar_scope: SidebarScope = "include"
    ) -> list[SessionHistoryMetadataDAO]:
        """Synchronously read the readable metadata records and keep the newest ``limit``.

        Args:
            limit (int): Maximum number of records to return.
            sidebar_scope (SidebarScope): ``omit`` drops sidebar discussions before the limit applies.

        Returns:
            list[SessionHistoryMetadataDAO]: At most ``limit`` records, newest ``updated_at`` first.
        """
        readable_metadata: list[SessionHistoryMetadataDAO] = []
        for path in self._iter_metadata_paths():
            try:
                readable_metadata.append(self._read_metadata_file_sync(path=path))
            except (OSError, ValueError):
                log_warning(msg="session_metadata_skipped", path=str(path))
        if sidebar_scope == "omit":
            readable_metadata = [metadata for metadata in readable_metadata if metadata.sidebar is None]
        readable_metadata.sort(key=lambda metadata: metadata.updated_at, reverse=True)
        return readable_metadata[:limit]

    def _list_sidebar_sessions_sync(self, *, parent_session_id: str) -> tuple[SessionHistoryMetadataDAO, ...]:
        """Read every contained, bounded ``session.json`` once and keep this parent's sidebars.

        Args:
            parent_session_id (str): The parent to match exactly.

        Returns:
            tuple[SessionHistoryMetadataDAO, ...]: Matching records, oldest ``created_at`` first.
        """
        if not self._root.is_dir():
            return ()
        matches: list[SessionHistoryMetadataDAO] = []
        for session_dir in sorted(self._root.iterdir()):
            metadata: Optional[SessionHistoryMetadataDAO] = self._read_contained_metadata_sync(
                session_dir=session_dir
            )
            if metadata is not None and metadata.sidebar is not None:
                if metadata.parent_session_id == parent_session_id:
                    matches.append(metadata)
        return tuple(sorted(matches, key=lambda metadata: metadata.created_at))

    @staticmethod
    def _read_contained_metadata_sync(*, session_dir: Path) -> Optional[SessionHistoryMetadataDAO]:
        """Read one session's ``session.json`` without following a symlink, within the size bound.

        Args:
            session_dir (Path): A direct child of the history root.

        Returns:
            Optional[SessionHistoryMetadataDAO]: The record, or ``None`` when it is missing, linked,
                not a regular file, too large or unreadable.
        """
        try:
            if session_dir.is_symlink() or not session_dir.is_dir():
                return None
            descriptor: int = os.open(
                session_dir / "session.json",
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            )
        except OSError:
            return None
        try:
            status: os.stat_result = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode) or status.st_size > _SIDEBAR_METADATA_MAX_BYTES:
                return None
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                payload: Any = json.loads(stream.read(_SIDEBAR_METADATA_MAX_BYTES + 1))
            return SessionHistoryMetadataDAO.model_validate(payload)
        except (OSError, ValueError):
            return None
        finally:
            os.close(descriptor)

    def _finalize_sidebar_session_sync(
        self, *, session_id: str, parent_session_id: str, status: Literal["completed", "failed"]
    ) -> SessionHistoryMetadataDAO:
        """Store a terminal sidebar status once; see ``finalize_sidebar_session``."""
        metadata: SessionHistoryMetadataDAO = self._read_metadata_sync(session_id=session_id)
        sidebar: Optional[SidebarSessionDAO] = metadata.sidebar
        if sidebar is None or metadata.parent_session_id != parent_session_id:
            raise ValueError(f"{session_id} is not a sidebar of {parent_session_id}")
        if sidebar.status == status:
            return metadata
        if sidebar.status != "open":
            raise ValueError(f"sidebar {session_id} is already {sidebar.status}")
        metadata.sidebar = sidebar.with_status(status=status)
        metadata.updated_at = datetime.now(timezone.utc)
        self._write_metadata_sync(metadata=metadata)
        return metadata

    @staticmethod
    def _read_metadata_file_sync(*, path: Path) -> SessionHistoryMetadataDAO:
        """Parse one ``session.json`` strictly; invalid content raises instead of being skipped.

        Args:
            path (Path): The session's ``session.json``.

        Returns:
            SessionHistoryMetadataDAO: The parsed metadata.

        Raises:
            OSError: When the file cannot be read.
            ValueError: When the content is not valid JSON or not valid metadata.
        """
        payload: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return SessionHistoryMetadataDAO.model_validate(payload)

    def _resolve_session_reference_sync(self, *, reference: str) -> str:
        """Synchronously resolve a session id or normalized name.

        Args:
            reference (str): Operator-provided resume reference.

        Returns:
            str: Resolved canonical session id.

        Raises:
            ValueError: When the reference cannot be resolved or resolves ambiguously.
        """
        exact_session_id: str = reference.strip()
        if exact_session_id and self._metadata_path(session_id=exact_session_id).exists():
            return exact_session_id
        normalized_key: str = normalize_session_name_key(session_name=reference)
        matches: list[SessionHistoryMetadataDAO] = [
            metadata
            for metadata in self._load_all_metadata_sync()
            if metadata.session_name_key == normalized_key
        ]
        if len(matches) == 1:
            return matches[0].session_id
        if len(matches) > 1:
            raise ValueError(f"ambiguous session reference: {reference}; use the raw session id instead")
        raise ValueError(f"unknown session reference: {reference}")

    def _rename_session_sync(
        self,
        *,
        session_id: str,
        session_name: str,
    ) -> SessionHistoryMetadataDAO:
        """Synchronously rewrite session metadata with a human-readable name.

        Args:
            session_id (str): Session whose metadata should be updated.
            session_name (str): User-facing human-readable session name.

        Returns:
            SessionHistoryMetadataDAO: Persisted updated metadata.

        Raises:
            ValueError: When the normalized name is blank or already owned by another session.
        """
        metadata: SessionHistoryMetadataDAO = self._read_metadata_sync(session_id=session_id)
        normalized_key: str = normalize_session_name_key(session_name=session_name)
        self._assert_session_name_key_available(
            session_name_key=normalized_key,
            owning_session_id=session_id,
        )
        metadata.session_name = session_name.strip()
        metadata.session_name_key = normalized_key
        metadata.updated_at = datetime.now(timezone.utc)
        self._write_metadata_sync(metadata=metadata)
        return metadata

    def _assert_session_name_key_available(
        self,
        *,
        session_name_key: str,
        owning_session_id: str,
    ) -> None:
        """Raise when another session already owns ``session_name_key``.

        Args:
            session_name_key (str): Normalized key being claimed.
            owning_session_id (str): Session currently being updated.

        Raises:
            ValueError: When another session already owns the key.
        """
        for metadata in self._load_all_metadata_sync():
            if metadata.session_id == owning_session_id:
                continue
            if metadata.session_name_key != session_name_key:
                continue
            raise ValueError(f"session name already in use: {metadata.session_name or session_name_key}")

    def _ensure_root(self) -> None:
        """Create the history root directory tree with private permissions."""
        self._root.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        # Re-chmod the leaf so a hand-edited mode is corrected.
        try:
            self._root.chmod(_DIR_MODE)
        except FileNotFoundError:
            pass

    def _ensure_session_dir(self, *, path: Path) -> None:
        """Create one session directory with private permissions."""
        path.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        path.chmod(_DIR_MODE)

    def _read_metadata_sync(
        self,
        *,
        session_id: str,
    ) -> SessionHistoryMetadataDAO:
        """Synchronously parse ``session.json`` for ``session_id``."""
        path: Path = self._metadata_path(session_id=session_id)
        if not path.exists():
            raise FileNotFoundError(f"No persisted session metadata at {path}; call ensure_session first.")
        payload: dict = json.loads(path.read_text(encoding="utf-8"))
        return SessionHistoryMetadataDAO.model_validate(payload)

    def _update_metadata_model_name_sync(
        self,
        *,
        session_id: str,
        model_name: str,
    ) -> None:
        """Synchronously set ``model_name`` on persisted metadata and rewrite."""
        metadata: SessionHistoryMetadataDAO = self._read_metadata_sync(session_id=session_id)
        metadata.model_name = model_name
        metadata.updated_at = datetime.now(timezone.utc)
        self._write_metadata_sync(metadata=metadata)

    def _update_session_metadata_sync(
        self,
        *,
        session_id: str,
        topic_name: Optional[str],
    ) -> None:
        """Synchronously set the given optional fields on persisted metadata and rewrite.

        Args:
            session_id (str): The session whose metadata to update.
            topic_name (Optional[str]): Generated topic to persist; ``None`` keeps the stored value.
        """
        metadata: SessionHistoryMetadataDAO = self._read_metadata_sync(session_id=session_id)
        if topic_name is not None:
            metadata.topic_name = topic_name
        metadata.updated_at = datetime.now(timezone.utc)
        self._write_metadata_sync(metadata=metadata)

    def _write_metadata_sync(
        self,
        *,
        metadata: SessionHistoryMetadataDAO,
    ) -> None:
        """Atomically rewrite ``session.json`` via temp file + rename."""
        path: Path = self._metadata_path(session_id=metadata.session_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        path.parent.chmod(_DIR_MODE)
        payload: str = CredentialResolver.redact_openrouter_text(text=metadata.model_dump_json(indent=2))
        self._metadata_writer(path=path, payload=payload)

    @staticmethod
    def write_metadata_file(*, path: Path, payload: str) -> None:
        """Write serialized metadata atomically; injectable filesystem boundary.

        Args:
            path: Destination metadata file in the ensured session directory.
            payload: Already-redacted serialized metadata.
        """
        tmp: Path = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.chmod(_FILE_MODE)
        tmp.replace(path)

    def _append_event_line(self, *, event: SessionHistoryEventDAO) -> None:
        """Append one JSONL line to ``events.jsonl`` and fsync."""
        path: Path = self._events_path(session_id=event.session_id)
        is_new: bool = not path.exists()
        line: str = CredentialResolver.redact_openrouter_text(text=event.model_dump_json())
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if is_new:
            path.chmod(_FILE_MODE)

    def _compact_to_boundary_sync(
        self,
        *,
        session_id: str,
        events: list[SessionHistoryEventDAO],
        result: CompactionResult,
        turn_id: str,
    ) -> SessionHistoryEventDAO:
        """Synchronously commit one all-or-nothing compaction candidate.

        Args:
            session_id (str): Session owner.
            events (list[SessionHistoryEventDAO]): Pre-compaction events.
            result (CompactionResult): LLM-produced summary metadata.
            turn_id (str): Compaction-originating turn id.

        Returns:
            SessionHistoryEventDAO: Summary assigned the transaction sequence.
        """
        metadata: SessionHistoryMetadataDAO = self._read_metadata_sync(session_id=session_id)
        sequence: int = metadata.latest_sequence + 1
        summary_event: SessionHistoryEventDAO = SessionHistoryEventDAO(
            session_id=session_id,
            turn_id=turn_id,
            kind="compaction_summary",
            sequence=sequence,
            payload=SessionHistoryEventPayloadDAO(
                content=result.summary_text,
                token_usage=math.ceil(len(result.summary_text) / 4),
                metadata={
                    "first_kept_entry_id": result.first_kept_entry_id,
                    "cut_point_entry_id": result.cut_point_entry_id,
                    "tokens_before": result.tokens_before,
                    "tokens_after": result.tokens_after,
                },
            ),
        )
        retain_from_sequence: int = self._resolve_retain_boundary_sequence(
            events=events,
            first_kept_entry_id=result.first_kept_entry_id,
        )
        candidate_events: list[SessionHistoryEventDAO] = self._build_post_compaction_events(
            events=events,
            retain_from_sequence=retain_from_sequence,
            summary_event=summary_event,
        )
        self._commit_compaction_transaction(
            session_id=session_id,
            candidate_events=candidate_events,
            metadata=metadata,
            sequence=sequence,
        )
        return summary_event

    def _truncate_to_compaction_boundary_sync(
        self,
        *,
        session_id: str,
        events: list[SessionHistoryEventDAO],
        first_kept_entry_id: str,
        summary_event: SessionHistoryEventDAO,
    ) -> None:
        """Synchronously rewrite events.jsonl to the post-compaction boundary.

        Args:
            session_id (str): Session owner.
            events (list[SessionHistoryEventDAO]): Pre-compaction event list.
            first_kept_entry_id (str): ``event_id`` of the first retained event.
            summary_event (SessionHistoryEventDAO): The compaction summary event
                to include at the end of the new file.

        Raises:
            FileNotFoundError: When ``events.jsonl`` does not exist.
            ValueError: When ``first_kept_entry_id`` cannot be resolved.
        """
        retain_from_sequence: int = self._resolve_retain_boundary_sequence(
            events=events,
            first_kept_entry_id=first_kept_entry_id,
        )
        new_events: list[SessionHistoryEventDAO] = self._build_post_compaction_events(
            events=events,
            retain_from_sequence=retain_from_sequence,
            summary_event=summary_event,
        )
        self._atomic_replace_events_file(
            session_id=session_id,
            new_events=new_events,
        )

    @staticmethod
    def _resolve_retain_boundary_sequence(
        *,
        events: list[SessionHistoryEventDAO],
        first_kept_entry_id: str,
    ) -> int:
        """Return the sequence of the first retained event.

        Args:
            events (list[SessionHistoryEventDAO]): Pre-compaction event list.
            first_kept_entry_id (str): ``event_id`` to resolve.

        Returns:
            int: Sequence number of the matching event.

        Raises:
            ValueError: When no event in ``events`` carries ``first_kept_entry_id``.
        """
        for event in events:
            if event.event_id == first_kept_entry_id:
                return event.sequence
        raise ValueError(f"first_kept_entry_id {first_kept_entry_id!r} not found in events")

    @staticmethod
    def _build_post_compaction_events(
        *,
        events: list[SessionHistoryEventDAO],
        retain_from_sequence: int,
        summary_event: SessionHistoryEventDAO,
    ) -> list[SessionHistoryEventDAO]:
        """Build the retained-tail + summary list for the new events.jsonl.

        Args:
            events (list[SessionHistoryEventDAO]): Pre-compaction event list.
            retain_from_sequence (int): Sequence of the first event to retain.
            summary_event (SessionHistoryEventDAO): Compaction summary to append.

        Returns:
            list[SessionHistoryEventDAO]: Retained tail events followed by the
                compaction summary.
        """
        retained_tail: list[SessionHistoryEventDAO] = [
            e for e in events if e.sequence >= retain_from_sequence
        ]
        return retained_tail + [summary_event]

    def _atomic_replace_events_file(
        self,
        *,
        session_id: str,
        new_events: list[SessionHistoryEventDAO],
    ) -> None:
        """Replace active events using the recoverable compaction transaction.

        Compatibility callers do not update metadata, but still receive the
        candidate/archive/activation recovery guarantees of the store command.

        Args:
            session_id (str): Session owner.
            new_events (list[SessionHistoryEventDAO]): Events for the candidate log.
        """
        metadata: SessionHistoryMetadataDAO = self._read_metadata_sync(session_id=session_id)
        self._commit_compaction_transaction(
            session_id=session_id,
            candidate_events=new_events,
            metadata=metadata,
            sequence=None,
        )

    def _commit_compaction_transaction(
        self,
        *,
        session_id: str,
        candidate_events: list[SessionHistoryEventDAO],
        metadata: SessionHistoryMetadataDAO,
        sequence: Optional[int],
    ) -> None:
        """Durably activate candidate events and optionally advance metadata.

        The pre-transaction active and metadata files are left byte-identical on
        every ordinary failure. If restoration fails after archival, the typed
        error names the deterministic archive for reader-side recovery.

        Args:
            session_id (str): Session owner.
            candidate_events (list[SessionHistoryEventDAO]): Candidate log contents.
            metadata (SessionHistoryMetadataDAO): Pre-transaction metadata object.
            sequence (Optional[int]): New high-water sequence, or ``None`` for
                legacy truncation callers that do not advance metadata.

        Raises:
            HistoryCompactionRecoveryError: When restoring an archived active log fails.
        """
        active_path: Path = self._events_path(session_id=session_id)
        if not active_path.exists():
            raise FileNotFoundError(
                f"events.jsonl not found for session {session_id!r}; call ensure_session first"
            )
        candidate_path: Path = active_path.with_suffix(active_path.suffix + ".compaction-candidate")
        archive_path: Path = self._next_compaction_archive_path(active_path=active_path)
        self._write_events_to_path(path=candidate_path, events=candidate_events)
        archive_created: bool = False
        try:
            active_path.replace(archive_path)
            archive_created = True
            candidate_path.replace(active_path)
            self._write_compaction_metadata(
                metadata=metadata,
                sequence=sequence,
            )
        except Exception:
            self._recover_failed_compaction_activation(
                archive_created=archive_created,
                active_path=active_path,
                archive_path=archive_path,
                candidate_path=candidate_path,
            )
            raise

    def _recover_failed_compaction_activation(
        self,
        *,
        archive_created: bool,
        active_path: Path,
        archive_path: Path,
        candidate_path: Path,
    ) -> None:
        """Restore pre-transaction state after a failed activation step.

        Args:
            archive_created (bool): Whether the live file was moved to archive.
            active_path (Path): Live event-log destination.
            archive_path (Path): Preserved pre-transaction archive.
            candidate_path (Path): Unactivated candidate file.
        """
        self._remove_path_if_exists(path=candidate_path)
        if not archive_created:
            return
        self._restore_archived_active_or_raise(
            active_path=active_path,
            archive_path=archive_path,
        )

    def _write_compaction_metadata(
        self,
        *,
        metadata: SessionHistoryMetadataDAO,
        sequence: Optional[int],
    ) -> None:
        """Advance metadata only after the candidate has become active.

        Args:
            metadata (SessionHistoryMetadataDAO): Metadata copied from durable state.
            sequence (Optional[int]): New sequence, or ``None`` when unchanged.
        """
        if sequence is None:
            return
        metadata.latest_sequence = sequence
        metadata.updated_at = datetime.now(timezone.utc)
        self._write_metadata_sync(metadata=metadata)

    def _next_compaction_archive_path(self, *, active_path: Path) -> Path:
        """Return a collision-free deterministic archive path for one transaction.

        Args:
            active_path (Path): Current active event-log path.

        Returns:
            Path: Unused archive path in the active log directory.
        """
        index: int = 1
        while True:
            candidate: Path = active_path.parent / f"{_COMPACTION_ARCHIVE_PREFIX}compaction-{index}.jsonl"
            if not candidate.exists():
                return candidate
            index += 1

    def _restore_archived_active_or_raise(
        self,
        *,
        active_path: Path,
        archive_path: Path,
    ) -> None:
        """Restore the archived active log after a post-archive transaction failure.

        Args:
            active_path (Path): Destination live log path.
            archive_path (Path): Pre-transaction archive path.

        Raises:
            HistoryCompactionRecoveryError: When archive restoration itself fails.
        """
        try:
            self._remove_path_if_exists(path=active_path)
            archive_path.replace(active_path)
        except OSError as exc:
            raise HistoryCompactionRecoveryError(
                active_path=active_path,
                archive_path=archive_path,
            ) from exc

    def _recover_compaction_archive_if_needed(self, *, active_path: Path) -> None:
        """Restore the oldest deterministic archive when no active log exists.

        Args:
            active_path (Path): Expected active events file.

        Raises:
            HistoryCompactionRecoveryError: When an archive exists but cannot be restored.
        """
        if active_path.exists():
            return
        archives: list[Path] = sorted(active_path.parent.glob(f"{_COMPACTION_ARCHIVE_PREFIX}*.jsonl"))
        if not archives:
            return
        archive_path: Path = archives[0]
        try:
            archive_path.replace(active_path)
        except OSError as exc:
            raise HistoryCompactionRecoveryError(
                active_path=active_path,
                archive_path=archive_path,
            ) from exc

    @staticmethod
    def _remove_path_if_exists(*, path: Path) -> None:
        """Remove a file when present.

        Args:
            path (Path): Candidate file to remove.
        """
        try:
            path.unlink()
        except FileNotFoundError:
            return

    @staticmethod
    def _write_events_to_path(
        *,
        path: Path,
        events: list[SessionHistoryEventDAO],
    ) -> None:
        """Serialize ``events`` as JSONL to ``path`` and fsync.

        Args:
            path (Path): Destination file path (will be created or overwritten).
            events (list[SessionHistoryEventDAO]): Events to write, one per line.
        """
        lines: str = CredentialResolver.redact_openrouter_text(
            text="\n".join(e.model_dump_json() for e in events) + "\n"
        )
        with path.open("w", encoding="utf-8") as handle:
            handle.write(lines)
            handle.flush()
            os.fsync(handle.fileno())
        path.chmod(_FILE_MODE)
