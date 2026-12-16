"""Structural protocol that both session-history store implementations satisfy.

``FilesystemSessionHistoryStore`` (flat JSONL) and
``TreeBasedFileSystemSessionHistoryStore`` (turn-grouped tree) expose the
same async public surface. Code that only needs to read/write history
should type against ``SessionHistoryStoreProtocol`` rather than a
concrete class.

Both stores are runtime-compatible without registering as virtual
subclasses — duck-typing is enough because the TUI/session code only
calls the methods listed here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional, Protocol, runtime_checkable

from src.agents.slo_agent.history.dao import (
    HISTORY_OBSERVATION_MAX_BYTES,
    HISTORY_OBSERVATION_MAX_EVENTS,
    HistoryObservationWindowDAO,
    SessionHistoryEventDAO,
    SessionHistoryMetadataDAO,
    SessionRole,
    SidebarSessionDAO,
)
from src.agents.slo_agent.compaction.compacter import CompactionResult

__all__ = ["SessionHistoryStoreProtocol"]


@runtime_checkable
class SessionHistoryStoreProtocol(Protocol):
    """Async read/write interface shared by both history-store implementations."""

    @property
    def root(self) -> Path:
        """Resolved absolute history root directory."""
        ...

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

        The lineage arguments apply only when the metadata is first created; an existing
        session keeps the lineage it was created with (113.a.2.12).

        Args:
            session_id (str): The session identifier.
            workdir (Path): Workdir captured at session creation.
            model_name (Optional[str]): Active model name.
            workspace_file (Optional[Path]): Optional workspace file.
            parent_session_id (Optional[str]): Canonical UUID of the launching session, or None.
            session_role (SessionRole): Who launched the session. Defaults to ``primary``.
            sidebar (Optional[SidebarSessionDAO]): Sidebar-discussion facts, persisted at creation only.

        Returns:
            SessionHistoryMetadataDAO: Persisted (or existing) metadata.
        """
        ...

    async def list_sidebar_sessions(self, *, parent_session_id: str) -> tuple[SessionHistoryMetadataDAO, ...]:
        """Return the sidebar discussions whose parent is exactly ``parent_session_id`` (never writes).

        Args:
            parent_session_id (str): The primary session's identifier.

        Returns:
            tuple[SessionHistoryMetadataDAO, ...]: Sidebar records, oldest first.
        """
        ...

    async def finalize_sidebar_session(
        self,
        *,
        session_id: str,
        parent_session_id: str,
        status: Literal["completed", "failed"],
    ) -> SessionHistoryMetadataDAO:
        """Atomically move a sidebar from ``open`` to ``completed`` or ``failed``.

        Repeating the identical terminal status is a no-op; any other stored state is refused.

        Args:
            session_id (str): The sidebar session.
            parent_session_id (str): The parent the record must name.
            status (Literal["completed", "failed"]): Terminal status to store.

        Returns:
            SessionHistoryMetadataDAO: The stored record.

        Raises:
            ValueError: When the session is not that parent's sidebar or holds a different terminal status.
        """
        ...

    async def read_metadata(self, *, session_id: str) -> SessionHistoryMetadataDAO:
        """Return the persisted metadata for ``session_id``.

        Args:
            session_id (str): The session identifier.

        Returns:
            SessionHistoryMetadataDAO: Parsed metadata.
        """
        ...

    async def write_metadata(self, *, metadata: SessionHistoryMetadataDAO) -> None:
        """Overwrite the metadata file atomically.

        Args:
            metadata (SessionHistoryMetadataDAO): Metadata to persist.
        """
        ...

    async def update_metadata_model_name(
        self,
        *,
        session_id: str,
        model_name: str,
    ) -> None:
        """Update ``session.json``'s ``model_name`` and bump ``updated_at``.

        Args:
            session_id (str): The session to update.
            model_name (str): The routed model name to persist.
        """
        ...

    async def update_session_metadata(
        self,
        *,
        session_id: str,
        topic_name: Optional[str] = None,
    ) -> None:
        """Update optional ``session.json`` fields and bump ``updated_at``.

        Only the fields passed (not ``None``) change.

        Args:
            session_id (str): The session to update.
            topic_name (Optional[str]): Generated topic to persist (113.a.2.7).
        """
        ...

    async def append_event(
        self,
        *,
        event: SessionHistoryEventDAO,
    ) -> SessionHistoryEventDAO:
        """Append one canonical event, stamp its sequence, and persist.

        Args:
            event (SessionHistoryEventDAO): The event to persist.

        Returns:
            SessionHistoryEventDAO: The event with assigned ``sequence``
                and computed ``token_usage``.
        """
        ...

    async def load_events(
        self,
        *,
        session_id: str,
    ) -> list[SessionHistoryEventDAO]:
        """Load every event for ``session_id`` in append order.

        Args:
            session_id (str): The session identifier.

        Returns:
            list[SessionHistoryEventDAO]: Events sorted by ``sequence``.
        """
        ...

    async def load_observation_window(
        self,
        *,
        session_id: str,
        max_bytes: int = HISTORY_OBSERVATION_MAX_BYTES,
        max_events: int = HISTORY_OBSERVATION_MAX_EVENTS,
    ) -> HistoryObservationWindowDAO:
        """Read a bounded public-observation input without repairing history.

        Progress observation only; inference replay and export use ``load_events``.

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
        ...

    async def session_exists(self, *, session_id: str) -> bool:
        """Return ``True`` iff the session directory and metadata exist.

        Args:
            session_id (str): The session identifier.

        Returns:
            bool: Whether the session has been ensured before.
        """
        ...

    async def rebuild_transcript(
        self,
        *,
        session_id: str,
        markdown: str,
    ) -> Path:
        """Write a derived ``transcript.md`` for ``session_id``.

        Args:
            session_id (str): The session identifier.
            markdown (str): Pre-rendered markdown body.

        Returns:
            Path: The transcript file path.
        """
        ...

    async def resolve_session_reference(self, *, reference: str) -> str:
        """Resolve a session id or unique session name to ``session_id``.

        Args:
            reference (str): Operator-provided resume reference.

        Returns:
            str: Resolved canonical ``session_id``.
        """
        ...

    async def rename_session(
        self,
        *,
        session_id: str,
        session_name: str,
    ) -> SessionHistoryMetadataDAO:
        """Persist a human-readable session name for an existing session.

        Args:
            session_id (str): Session to update.
            session_name (str): User-facing name.

        Returns:
            SessionHistoryMetadataDAO: Updated metadata.
        """
        ...

    async def compact_to_boundary(
        self,
        *,
        session_id: str,
        events: list[SessionHistoryEventDAO],
        result: CompactionResult,
        turn_id: str,
    ) -> SessionHistoryEventDAO:
        """Atomically activate a retained tail plus one compaction summary.

        Writes and fsyncs a candidate, archives the active log at a deterministic
        collision-free path, activates the candidate, then advances metadata.
        Post-archive failures restore the archive; a failed restore raises
        ``HistoryCompactionRecoveryError`` and readers restore that archive
        before parsing history.

        Args:
            session_id (str): Session owning the durable history.
            events (list[SessionHistoryEventDAO]): Validated pre-compaction events.
            result (CompactionResult): LLM summary and boundary bookkeeping.
            turn_id (str): Turn that initiated this compaction.

        Returns:
            SessionHistoryEventDAO: The durably activated summary event.
        """
        ...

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

        Args:
            session_id (str): The session to append to.
            summary (str): LLM-generated summary of the compacted portion.
            first_kept_entry_id (str): ``event_id`` of the first event in
                the retained tail.
            cut_point_entry_id (str): ``event_id`` of the last compacted event.
            tokens_before (int): Estimated token count of the compacted events.
            tokens_after (int): Estimated token count of the summary text.

        Returns:
            SessionHistoryEventDAO: The persisted compaction_summary event.
        """
        ...

    async def truncate_to_compaction_boundary(
        self,
        *,
        session_id: str,
        events: list[SessionHistoryEventDAO],
        first_kept_entry_id: str,
        summary_event: SessionHistoryEventDAO,
    ) -> None:
        """Rewrite events.jsonl to the retained tail plus the compaction summary.

        After compaction the JSONL is atomically replaced so that
        ``CompactionChecker.should_compact`` sums only the active events.
        The pre-compaction file is archived in the same session directory.

        Args:
            session_id (str): Session whose ``events.jsonl`` will be rewritten.
            events (list[SessionHistoryEventDAO]): Pre-compaction event list in
                sequence order, as passed to ``Compacter.compact()``.
            first_kept_entry_id (str): ``event_id`` of the first retained event
                from ``CompactionResult.first_kept_entry_id``.
            summary_event (SessionHistoryEventDAO): The ``compaction_summary``
                event returned by ``CompactedSessionUpdater.update()``.

        Raises:
            FileNotFoundError: When ``events.jsonl`` does not exist.
            ValueError: When ``first_kept_entry_id`` cannot be resolved.
        """
        ...
