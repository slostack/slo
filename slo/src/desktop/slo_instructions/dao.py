"""Wire shapes of the SLO.md tabs' operations (114.b.S2 §4.2).

The editor's file operations reuse the workspace payloads (114.a.4–5) with a fixed access id in place of a session,
as the user skills do. Each path is narrowed to the two instruction files: ``SloInstructionFileName`` is the
allow-list, so a request for any other file of ``~/.slo`` (the settings file, sessions, logs) fails validation before
any file access.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from src.agents.slo_agent.project_context.service import (
    ALWAYS_FOLLOW_FILE_NAME,
    GLOBAL_INSTRUCTIONS_FILE_NAME,
)
from src.desktop.protocol import WorkspaceReadPayloadDAO, WorkspaceStatPayloadDAO
from src.desktop.workspace.dao import WorkspaceWritePayloadDAO

__all__ = [
    "SLO_INSTRUCTIONS_ACCESS_ID",
    "SloInstructionDocumentDAO",
    "SloInstructionFileName",
    "SloInstructionListDAO",
    "SloInstructionRole",
    "SloInstructionsReadPayloadDAO",
    "SloInstructionsStatPayloadDAO",
    "SloInstructionsWritePayloadDAO",
]

SLO_INSTRUCTIONS_ACCESS_ID: Literal["slo_instructions"] = "slo_instructions"
"""Where a workspace request names its session, an instructions request names this fixed id."""

SloInstructionFileName = Annotated[
    str,
    StringConstraints(
        pattern=rf"^(?:{re.escape(GLOBAL_INSTRUCTIONS_FILE_NAME)}|{re.escape(ALWAYS_FOLLOW_FILE_NAME)})$"
    ),
]
"""The only files the tabs read and write: the names ``ProjectContextDiscovery`` reads from the global folder."""

SloInstructionRole = Literal["global", "always_follow"]
"""How Slo reads a file: ``global`` first in every prompt, ``always_follow`` last."""

_ACCESS_ID_DESCRIPTION: str = "Fixed: the global instructions folder stands where a session's worktree would."
_PATH_DESCRIPTION: str = "One of the two instruction files, relative to the global folder."


class SloInstructionsStatPayloadDAO(WorkspaceStatPayloadDAO):
    """Payload of ``slo_instructions_stat``: stamps of the open instruction files, for the editor's change watcher."""

    session_id: Literal["slo_instructions"] = Field(
        default=SLO_INSTRUCTIONS_ACCESS_ID, description=_ACCESS_ID_DESCRIPTION
    )
    paths: list[SloInstructionFileName] = Field(min_length=1, max_length=2, description=_PATH_DESCRIPTION)


class SloInstructionsReadPayloadDAO(WorkspaceReadPayloadDAO):
    """Payload of ``slo_instructions_read``: one chunk of one instruction file."""

    session_id: Literal["slo_instructions"] = Field(
        default=SLO_INSTRUCTIONS_ACCESS_ID, description=_ACCESS_ID_DESCRIPTION
    )
    path: SloInstructionFileName = Field(description=_PATH_DESCRIPTION)


class SloInstructionsWritePayloadDAO(WorkspaceWritePayloadDAO):
    """Payload of ``slo_instructions_write``: a whole instruction file, against the version it replaces."""

    session_id: Literal["slo_instructions"] = Field(
        default=SLO_INSTRUCTIONS_ACCESS_ID, description=_ACCESS_ID_DESCRIPTION
    )
    path: SloInstructionFileName = Field(description=_PATH_DESCRIPTION)


class SloInstructionDocumentDAO(BaseModel):
    """One instruction file as the tabs show it."""

    model_config = ConfigDict(frozen=True)

    path: SloInstructionFileName = Field(description=_PATH_DESCRIPTION)
    role: SloInstructionRole = Field(description="How Slo reads the file.")
    exists: bool = Field(
        description="True when a regular file is there; a blank file exists but Slo skips it."
    )


class SloInstructionListDAO(BaseModel):
    """Response payload of ``slo_instructions_list``."""

    model_config = ConfigDict(frozen=True)

    folder: str = Field(
        description="The global instructions folder, resolved, shown to the user. Never logged."
    )
    documents: list[SloInstructionDocumentDAO] = Field(description="SLO.md first, then ALWAYS_FOLLOW.md.")
