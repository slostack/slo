"""Launch lineage of a session: which session started it, and in what role (113.a.2.12 §3).

One owner for two rules. ``for_headless_run`` decides what a ``slo run`` stores when its session is first
created. ``from_stored`` decides what a persisted session shows, including the legacy ``children/``
derivation for sessions written before 113.a.2.12. Both keep a parent only when it is a canonical UUID.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict

from config.logger import log_warning
from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO, SessionRole
from src.agents.slo_agent.sessions.identity import is_canonical_uuid_session_id

__all__ = ["INVALID_PARENT_LOG_MESSAGE", "SessionLineageDAO"]

INVALID_PARENT_LOG_MESSAGE: str = "session_parent_invalid"
"""Log message for a parent id that is dropped because it is not a canonical UUID."""


class SessionLineageDAO(BaseModel):
    """Who launched one session, and which session it belongs to.

    Fields:
        session_role (SessionRole): ``primary``, ``headless`` or ``sub_agent``.
        parent_session_id (Optional[str]): Canonical UUID of the launching session, or ``None``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_role: SessionRole
    parent_session_id: Optional[str] = None

    @classmethod
    def for_headless_run(
        cls,
        *,
        notify_session_id: Optional[str],
        pool_parent_session_id: Optional[str],
    ) -> SessionLineageDAO:
        """Decide what a ``slo run`` stores when its session is first created.

        WHAT: A run started by the sub-agent pool is a ``sub_agent`` of the orchestrator named in its
            environment. Any other run is ``headless``, and its parent is the ``--notify-session`` owner.
            A parent that is not a canonical UUID is dropped and logged; the run is never failed.
        WHO: HeadlessRunner, once per process, before its session is built.
        WHEN: At construction, so the stored lineage is fixed before the session's first write.

        Args:
            notify_session_id (Optional[str]): Value of ``--notify-session``, when given.
            pool_parent_session_id (Optional[str]): Orchestrator session id the pool put in the child's
                environment, when this run is a pool child.

        Returns:
            SessionLineageDAO: The role, and the canonical parent or ``None``.
        """
        if pool_parent_session_id is not None:
            return cls(
                session_role="sub_agent",
                parent_session_id=cls._parent_to_store(raw_session_id=pool_parent_session_id),
            )
        return cls(
            session_role="headless",
            parent_session_id=cls._parent_to_store(raw_session_id=notify_session_id),
        )

    @classmethod
    def from_stored(
        cls,
        *,
        metadata: SessionHistoryMetadataDAO,
        legacy_parent_session_id: Optional[str],
    ) -> SessionLineageDAO:
        """Read the lineage a persisted session shows, deriving it for sessions written before 113.a.2.12.

        WHAT: A stored parent that is a canonical UUID is shown as written. Without one, a session that an
            orchestrator's ``children/`` directory names is a ``sub_agent`` of that orchestrator. Anything
            else shows its stored role (``primary`` when none is stored) and no parent.
        WHO: LiveSessionFinder, for each session it reports, with the children index it built for the
            same request.
        WHEN: On every read, so a stored field always overrides the directory the session sits in.

        Args:
            metadata (SessionHistoryMetadataDAO): The persisted ``session.json``.
            legacy_parent_session_id (Optional[str]): Orchestrator directory name that holds this session
                under ``children/``, or ``None`` when none does.

        Returns:
            SessionLineageDAO: The lineage to show.
        """
        stored_parent_session_id: Optional[str] = cls._canonical_or_none(
            raw_session_id=metadata.parent_session_id,
        )
        if stored_parent_session_id is None and legacy_parent_session_id is not None:
            return cls(
                session_role="sub_agent",
                parent_session_id=cls._canonical_or_none(raw_session_id=legacy_parent_session_id),
            )
        return cls(
            session_role=metadata.session_role or "primary",
            parent_session_id=stored_parent_session_id,
        )

    @classmethod
    def _parent_to_store(cls, *, raw_session_id: Optional[str]) -> Optional[str]:
        """Return the parent to store, logging once when a supplied id is not a canonical UUID.

        Args:
            raw_session_id (Optional[str]): Parent id as the launcher supplied it, or ``None``.

        Returns:
            Optional[str]: The id when canonical; ``None`` when absent or dropped.
        """
        parent_session_id: Optional[str] = cls._canonical_or_none(raw_session_id=raw_session_id)
        if raw_session_id is not None and parent_session_id is None:
            log_warning(msg=INVALID_PARENT_LOG_MESSAGE, session_id=raw_session_id)
        return parent_session_id

    @staticmethod
    def _canonical_or_none(*, raw_session_id: Optional[str]) -> Optional[str]:
        """Return ``raw_session_id`` when it is a canonical UUID, else ``None``. Never logs.

        Args:
            raw_session_id (Optional[str]): Candidate parent id, or ``None``.

        Returns:
            Optional[str]: The unchanged id when canonical; otherwise ``None``.
        """
        if raw_session_id is not None and is_canonical_uuid_session_id(value=raw_session_id):
            return raw_session_id
        return None
