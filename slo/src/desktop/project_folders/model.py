"""Resolved project folder records owned by the registry."""

from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ProjectFolder(BaseModel):
    """A durable reservation and its provisioning state."""

    model_config = ConfigDict(frozen=True)
    folder_id: UUID
    kind: Literal["workspace", "worktree"]
    name: str
    project_home: Path
    requested_project_home: str
    folder_path: Path
    destination_key: str
    created_at: datetime
    state: Literal["creating", "ready", "needs_attention", "failed"]
    problem: str | None = None
    branch: str | None = None
    base_commit: str | None = None

    @property
    def project_name(self) -> str:
        """Return the canonical project directory's name."""
        return self.project_home.name
