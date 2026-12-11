"""Summary DAO of a session shown in the desktop sidebar (113.a.2.1 §4.1)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO, SessionRole
from src.agents.slo_agent.sessions.lineage import SessionLineageDAO
from src.agents.slo_agent.sessions.ownership import OwnerKind
from src.desktop.history.dao import SessionActivity

__all__ = [
    "LocalSessionSummaryDAO",
    "SessionAvailability",
    "SessionRole",
    "is_canonical_session_id",
]

SessionAvailability = Literal["live", "headless", "stopped"]
"""Who, if anyone, is running a session right now (113.a.2.3 §2.1). LiveSessionFinder decides it."""

_SESSION_LABEL_ID_CHARACTERS: int = 8


def is_canonical_session_id(*, session_id: str) -> bool:
    """Return whether ``session_id`` is a UUID in canonical lowercase hyphenated form.

    Args:
        session_id (str): Candidate session id from a lease directory or a request.

    Returns:
        bool: True only when the text round-trips through ``UUID`` unchanged.
    """
    try:
        return str(UUID(session_id)) == session_id
    except ValueError:
        return False


class LocalSessionSummaryDAO(BaseModel):
    """One session as the desktop sidebar lists it. Derived on each request; never stored."""

    model_config = ConfigDict(frozen=True)

    session_id: str = Field(description="Canonical UUID of the Slo session.")
    label: str = Field(
        min_length=1,
        description="Session name, else generated topic, else 'Session ' plus the first 8 id characters.",
    )
    label_source: Literal["name", "topic", "first_message", "untitled"] = "untitled"
    topic_name: Optional[str] = Field(
        default=None, description="Generated short topic (113.a.2.7); None until the first answer."
    )
    short_id: str = Field(
        min_length=1, description="First 8 characters of session_id, shown under the label."
    )
    project_path: str = Field(description="Absolute project folder of the session.")
    project_name: str = Field(description="Last path segment of project_path.")
    updated_at: datetime = Field(description="UTC time of the latest history write.")
    availability: SessionAvailability = Field(
        description=(
            "live: a running window holds the lease and its agent participant is fresh. "
            "headless: the agent participant is fresh but no live lease exists (slo run or a workflow). "
            "stopped: neither signal holds."
        ),
    )
    activity: SessionActivity = Field(description="working, idle, or unknown when history is unavailable.")
    owner_kind: Optional[OwnerKind] = Field(
        default=None,
        description="Kind of window holding the live lease; None when the session is not live.",
    )
    parent_session_id: Optional[str] = Field(
        default=None,
        description=(
            "Canonical UUID of the session that launched this one (113.a.2.12); None for a root "
            "or when the parent is not canonical."
        ),
    )
    session_role: SessionRole = Field(
        default="primary",
        description="primary, headless or sub_agent (113.a.2.12). Stored, or derived for older sessions.",
    )

    @field_validator("session_id")
    @classmethod
    def validate_canonical_session_id(cls, value: str) -> str:
        """Reject ids that the history reader would refuse.

        Args:
            value (str): Session id being validated.

        Returns:
            str: The unchanged id.

        Raises:
            ValueError: When the id is not a canonical UUID.
        """
        if not is_canonical_session_id(session_id=value):
            raise ValueError("session_id must be a canonical UUID")
        return value

    @field_validator("parent_session_id")
    @classmethod
    def validate_canonical_parent_session_id(cls, value: Optional[str]) -> Optional[str]:
        """Reject a parent the desktop could not match to a listed session.

        Args:
            value (Optional[str]): Parent session id being validated, or None.

        Returns:
            Optional[str]: The unchanged value.

        Raises:
            ValueError: When a parent is given and is not a canonical UUID.
        """
        if value is not None and not is_canonical_session_id(session_id=value):
            raise ValueError("parent_session_id must be a canonical UUID or None")
        return value

    @classmethod
    def from_metadata(
        cls,
        *,
        metadata: SessionHistoryMetadataDAO,
        availability: SessionAvailability,
        activity: SessionActivity,
        owner_kind: Optional[OwnerKind],
        lineage: SessionLineageDAO,
        first_user_message_line: Optional[str] = None,
    ) -> LocalSessionSummaryDAO:
        """Build the summary of a session from its persisted metadata.

        Args:
            metadata (SessionHistoryMetadataDAO): The session's ``session.json`` contents.
            availability (SessionAvailability): Availability the caller established.
            activity (SessionActivity): Activity derived from the session's history.
            owner_kind (Optional[OwnerKind]): Kind of the live lease's owner, if any.
            lineage (SessionLineageDAO): The launch lineage the caller resolved for this session.

        Returns:
            LocalSessionSummaryDAO: The sidebar summary.
        """
        session_id: str = str(metadata.session_id)
        project_path: str = str(metadata.workdir)
        line: str = " ".join((first_user_message_line or "").partition("\n")[0].split())
        if len(line) > 80:
            line = line[:79] + "…"
        label = metadata.session_name or metadata.topic_name or line or "Untitled discussion"
        source = "name" if metadata.session_name else "topic" if metadata.topic_name else "first_message" if line else "untitled"
        return cls(
            session_id=session_id,
            label=label,
            label_source=source,
            topic_name=metadata.topic_name,
            short_id=session_id[:_SESSION_LABEL_ID_CHARACTERS],
            project_path=project_path,
            project_name=Path(project_path).name or project_path,
            updated_at=metadata.updated_at,
            availability=availability,
            activity=activity,
            owner_kind=owner_kind,
            parent_session_id=lineage.parent_session_id,
            session_role=lineage.session_role,
        )
