"""Wire shapes of the user skills operations (114.b.S §4.4).

The skill editor's file operations reuse the workspace payloads (114.a.4–5) with a fixed access id in place
of a session: the user skills folder stands where a session's worktree would, so confinement, chunked reads
and version-checked writes are the workspace's own. The id is absent on the wire; any other value is refused.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.desktop.protocol import (
    WorkspaceListFilesPayloadDAO,
    WorkspaceListPayloadDAO,
    WorkspaceReadPayloadDAO,
    WorkspaceStatPayloadDAO,
)
from src.desktop.workspace.dao import FileVersionDAO, WorkspaceWritePayloadDAO

__all__ = [
    "USER_SKILLS_ACCESS_ID",
    "USER_SKILL_SLUG_PATTERN",
    "UserSkillCreatePayloadDAO",
    "UserSkillCreatedDAO",
    "UserSkillListDAO",
    "UserSkillSummaryDAO",
    "UserSkillsListDirectoryPayloadDAO",
    "UserSkillsListFilesPayloadDAO",
    "UserSkillsReadPayloadDAO",
    "UserSkillsStatPayloadDAO",
    "UserSkillsWritePayloadDAO",
]

USER_SKILLS_ACCESS_ID: Literal["user_skills"] = "user_skills"
"""Where a workspace request names its session, a user skills request names this fixed id."""
USER_SKILL_SLUG_PATTERN: str = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
"""Kebab-case, as the ``create-user-skill`` skill prescribes. No slash, dot or space, so it is one folder."""
_ACCESS_ID_DESCRIPTION: str = "Fixed: the user skills folder stands where a session's worktree would."


class UserSkillsStatPayloadDAO(WorkspaceStatPayloadDAO):
    """Payload of ``user_skills_stat``: stamps of open skill files, for the editor's change watcher."""

    session_id: Literal["user_skills"] = Field(default=USER_SKILLS_ACCESS_ID, description=_ACCESS_ID_DESCRIPTION)


class UserSkillsListDirectoryPayloadDAO(WorkspaceListPayloadDAO):
    """Payload of ``user_skills_list_directory``: one folder of the user skills folder, for the explorer."""

    session_id: Literal["user_skills"] = Field(default=USER_SKILLS_ACCESS_ID, description=_ACCESS_ID_DESCRIPTION)


class UserSkillsListFilesPayloadDAO(WorkspaceListFilesPayloadDAO):
    """Payload of ``user_skills_list_files``: the quick-open index of the user skills folder."""

    session_id: Literal["user_skills"] = Field(default=USER_SKILLS_ACCESS_ID, description=_ACCESS_ID_DESCRIPTION)


class UserSkillsReadPayloadDAO(WorkspaceReadPayloadDAO):
    """Payload of ``user_skills_read``: one chunk of one skill file."""

    session_id: Literal["user_skills"] = Field(default=USER_SKILLS_ACCESS_ID, description=_ACCESS_ID_DESCRIPTION)


class UserSkillsWritePayloadDAO(WorkspaceWritePayloadDAO):
    """Payload of ``user_skills_write``: a whole skill file, against the version it replaces."""

    session_id: Literal["user_skills"] = Field(default=USER_SKILLS_ACCESS_ID, description=_ACCESS_ID_DESCRIPTION)


class UserSkillSummaryDAO(BaseModel):
    """One user skill as the list shows it."""

    model_config = ConfigDict(frozen=True)

    slug: str = Field(description="The skill's folder, relative to the user skills folder, posix.")
    path: str = Field(description="Its SKILL.md, relative to the user skills folder, posix.")
    name: str = Field(description="Front matter name, else the slug.")
    description: str = Field(description="Front matter description, else ''.")


class UserSkillListDAO(BaseModel):
    """Response payload of ``user_skills_list``."""

    model_config = ConfigDict(frozen=True)

    folder: str = Field(description="The user skills folder, resolved, shown to the user. Never logged.")
    skills: list[UserSkillSummaryDAO] = Field(description="Skills sorted by slug.")
    truncated: bool = Field(description="True when the skill limit or the walk deadline stopped the scan.")


class UserSkillCreatePayloadDAO(BaseModel):
    """Payload of ``user_skill_create``: a new skill folder with a SKILL.md made from the template."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    slug: str = Field(max_length=64, pattern=USER_SKILL_SLUG_PATTERN, description="Kebab-case folder name.")
    description: str = Field(
        min_length=1, max_length=300, pattern=r"^[^\x00-\x1f\x7f]+$", description="One line for the front matter."
    )


class UserSkillCreatedDAO(BaseModel):
    """Response payload of ``user_skill_create``: the new file, ready to open in the editor."""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="The new SKILL.md, relative to the user skills folder, posix.")
    version: FileVersionDAO = Field(description="Version of the bytes written.")
