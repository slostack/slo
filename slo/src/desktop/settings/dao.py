"""Desktop settings DAOs: what a session runs with, the models on offer, and a request receipt (113.a.2.5 §4.4, §5.7)."""

from __future__ import annotations

from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.agents.model_catalog.dao import ReasoningLevel
from src.auth.credential_dao import ProviderName
from src.channels.dao import ChannelMessageDAO

__all__ = [
    "ModelListDAO",
    "ModelOptionDAO",
    "SessionSettingsViewDAO",
    "SettingsReceiptDAO",
    "SettingsRequestState",
]

SettingsRequestState = Literal["pending", "applied", "refused", "superseded", "cancelled"]
"""Where one settings request stands: waiting, applied by the owner, refused, replaced by a newer one, or cancelled."""

_REFUSED_CANCEL_REASON: str = "refused"
_SUPERSEDED_CANCEL_REASON: str = "superseded"


class SessionSettingsViewDAO(BaseModel):
    """The settings the desktop shows for one session, and whether it may change them."""

    model_config = ConfigDict(frozen=True)

    model_name: Optional[str] = Field(description="Model name; None when no record and no saved model exist.")
    reasoning_level: Optional[ReasoningLevel] = Field(
        description="Reasoning level; None when it is not known (no settings record yet)."
    )
    source: Literal["live", "saved"] = Field(
        description="live: read from the running session's settings record; saved: from session.json."
    )
    can_change: bool = Field(description="True only while a running session can take a settings request.")


class ModelOptionDAO(BaseModel):
    """One model the signed-in user may switch to."""

    model_config = ConfigDict(frozen=True)

    model_name: str = Field(description="Canonical model name.")
    display_name: str = Field(description="Human-readable label.")
    provider: ProviderName = Field(description="Owning provider.")
    reasoning_levels: list[ReasoningLevel] = Field(
        description="Ordered supported levels; empty when reasoning is not adjustable."
    )
    default_reasoning_level: ReasoningLevel = Field(
        description="Level a session seeds when it switches to this model."
    )


class ModelListDAO(BaseModel):
    """Result of ``list_models``: signed-in models sorted by provider, then display name."""

    model_config = ConfigDict(frozen=True)

    models: list[ModelOptionDAO] = Field(description="Signed-in models.")


class SettingsReceiptDAO(BaseModel):
    """The desktop's view of one settings request it sent. Derived from the channel row, never stored."""

    model_config = ConfigDict(frozen=True)

    client_request_id: UUID = Field(description="Renderer-generated id; equals the channel row id.")
    session_id: str = Field(description="Recipient session id.")
    state: SettingsRequestState = Field(description="Pending, applied, refused, superseded or cancelled.")
    outcome_message: Optional[str] = Field(
        description="Slo's reason when the request was refused; None for every other state."
    )

    @classmethod
    def from_row(
        cls, *, request: ChannelMessageDAO, refusal: Optional[ChannelMessageDAO]
    ) -> "SettingsReceiptDAO":
        """Derive the receipt of one settings request from its row and, when refused, its reply.

        WHAT: Takes the state from the first matching rule: accepted, refused, superseded,
            any other cancellation, otherwise pending. The message is the refusal reply's text.
        WHO: DesktopSettingsSender on every request and receipt read.
        WHEN: Each time a receipt is asked for; it is never stored.

        Args:
            request (ChannelMessageDAO): The ``configure`` row the desktop sent.
            refusal (Optional[ChannelMessageDAO]): The refusal reply row, when one is stored.

        Returns:
            SettingsReceiptDAO: The receipt for the row's current state.
        """
        state: SettingsRequestState = _state_of(request=request)
        return cls(
            client_request_id=request.id,
            session_id=str(request.recipient_id),
            state=state,
            outcome_message=refusal.message_contents if state == "refused" and refusal is not None else None,
        )


def _state_of(*, request: ChannelMessageDAO) -> SettingsRequestState:
    """Return the receipt state of a settings request row using the first matching rule.

    Args:
        request (ChannelMessageDAO): The ``configure`` row.

    Returns:
        SettingsRequestState: applied, refused, superseded, cancelled or pending.
    """
    if request.accepted_at is not None:
        return "applied"
    if request.cancelled_at is None:
        return "pending"
    if request.cancel_reason == _REFUSED_CANCEL_REASON:
        return "refused"
    if request.cancel_reason == _SUPERSEDED_CANCEL_REASON:
        return "superseded"
    return "cancelled"
