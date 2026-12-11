"""JSONL request and response shapes for project folders."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from src.desktop.project_folders.model import ProjectFolder


class CreateProjectFolderPayloadDAO(BaseModel):
    """Requested association and workspace name."""

    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    kind: Literal["workspace", "worktree"]
    project_home: str
    name: str


class GetProjectFolderPayloadDAO(BaseModel):
    """Identity of a reservation."""

    model_config = ConfigDict(extra="forbid")
    folder_id: UUID


class ListProjectFoldersPayloadDAO(BaseModel):
    """Optional snapshot continuation."""

    model_config = ConfigDict(extra="forbid")
    after_folder_id: UUID | None = None
    revision: str | None = None

    @model_validator(mode="after")
    def validate_continuation(self) -> "ListProjectFoldersPayloadDAO":
        """Require the cursor and its snapshot revision together."""
        if (self.after_folder_id is None) != (self.revision is None):
            raise ValueError("after_folder_id and revision must be supplied together")
        return self


class ProjectFolderDAO(BaseModel):
    """Public folder fields; private replay and destination keys never leave the helper."""

    folder_id: UUID
    kind: Literal["workspace", "worktree"]
    name: str
    project_home: str
    project_name: str
    folder_path: str
    created_at: datetime
    state: Literal["creating", "ready", "needs_attention", "failed"]
    problem: str | None
    branch: str | None
    base_commit: str | None

    @classmethod
    def from_folder(cls, *, folder: ProjectFolder) -> "ProjectFolderDAO":
        """Project a registry record onto the public wire shape."""
        return cls(
            **folder.model_dump(
                exclude={"requested_project_home", "destination_key", "project_home", "folder_path"}
            ),
            project_home=str(folder.project_home),
            folder_path=str(folder.folder_path),
            project_name=folder.project_name,
        )


class ProjectFolderLookupDAO(BaseModel):
    """Optional result of a folder lookup."""

    folder: ProjectFolderDAO | None


class ProjectFolderPageDAO(BaseModel):
    """A page from a registry snapshot."""

    revision: str
    folders: list[ProjectFolderDAO]
    next_after_folder_id: UUID | None
