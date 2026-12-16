"""Typed values the sidebar send-to-parent journey passes between its owners (118.a.3 section 4)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["SidebarAnswerDAO"]


class SidebarAnswerDAO(BaseModel):
    """The final assistant text of one completed sidebar turn, exactly as stored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    turn_id: str = Field(min_length=1, description="Canonical sidebar turn ID the answer belongs to.")
    text: str = Field(description="Exact final answer text; never trimmed.")
