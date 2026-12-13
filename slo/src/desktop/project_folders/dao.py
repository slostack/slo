"""JSONL request and response shapes for project folders."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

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


class CheckProjectFolderPayloadDAO(BaseModel):
    """A typed absolute path the folder check resolves (08.a.1 §3.4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str = Field(min_length=1, max_length=4096)


class CheckedProjectFolderDAO(BaseModel):
    """The folder check's answer on success: the canonical path, symlinks resolved."""

    folder_path: str


class ListProjectFoldersPayloadDAO(BaseModel):
    """Optional snapshot continuation."""

    model_config = ConfigDict(extra="forbid")
    after_folder_id: UUID | None = None
    revision: str | None = None

    @model_validator(mode="after")
    def validate_continuation(self) -> "ListProjectFoldersPayloadDAO":
        """Require the cursor and its snapshot revision together.

        Returns:
            ListProjectFoldersPayloadDAO: This payload when consistent.

        Raises:
            ValueError: Only one of the cursor and the revision was supplied.
        """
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
        """Project a registry record onto the public wire shape.

        Args:
            folder (ProjectFolder): The registry record.

        Returns:
            ProjectFolderDAO: The record without private replay and destination keys.
        """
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


class ProjectFolderDeletionPreviewDAO(BaseModel):
    """What deleting one folder would do, for the confirm dialog (sidebar-delete)."""

    model_config = ConfigDict(frozen=True)

    folder_id: UUID
    kind: Literal["workspace", "worktree"]
    name: str
    folder_path: str
    branch: str | None = Field(description="Worktree branch; None for a workspace.")
    uncommitted_changes: int | None = Field(
        description="Count of uncommitted paths; None for a workspace or an uncountable worktree."
    )
    session_ids: list[str] = Field(description="Sessions whose workdir is the folder path or inside it.")
    running_session_ids: list[str] = Field(
        description="Subset of session_ids the live-session authority reports as live or headless."
    )


class ProjectFolderDeletionDAO(BaseModel):
    """Result of deleting one folder."""

    model_config = ConfigDict(frozen=True)

    folder_id: UUID
    deleted_session_ids: list[str] = Field(
        description="Sessions deleted because delete_sessions was true, descendants included."
    )
