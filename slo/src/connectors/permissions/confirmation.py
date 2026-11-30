"""Confirmation protocol and live gate holder shared by bound connector tools."""

from __future__ import annotations

import asyncio
from typing import Literal, Optional, Protocol, runtime_checkable
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    ConnectorActionClass,
)

ConfirmationReason = Literal[
    "user_approved",
    "user_denied",
    "headless_unavailable",
    "timed_out",
    "cancelled",
]


class ActionConfirmationRequestDAO(BaseModel):
    """Bind a complete redacted preview to one call and authorization generation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    confirmation_id: str = Field(description="Fresh UUID4 identity for this one approval request.")
    tool_call_id: str = Field(min_length=1, description="Model-emitted tool call identity.")
    connector_id: str = Field(description="Connector requesting permission to act.")
    action_id: str = Field(description="Connector action awaiting permission.")
    account_label: str = Field(description="Redacted provider account shown to the operator.")
    action_class: ConnectorActionClass = Field(description="Read or mutation classification.")
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="Digest of the frozen action payload.")
    authorization_fingerprint: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="Security facts the user is approving."
    )
    preview: ActionConfirmationPreviewDAO = Field(
        description="Complete redacted preview rendered to the operator."
    )

    @field_validator("confirmation_id")
    @classmethod
    def _require_confirmation_uuid4(cls, value: str) -> str:
        """Reject noncanonical confirmation identifiers."""
        confirmation_uuid: UUID = UUID(value)
        if confirmation_uuid.version != 4 or str(confirmation_uuid) != value:
            raise ValueError("confirmation_id must be a canonical UUID4")
        return value


class ApprovalResultDAO(BaseModel):
    """Return an approval or denial bound to every identity in the displayed request."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    confirmation_id: str = Field(description="Confirmation request UUID4 consumed by the operator.")
    tool_call_id: str = Field(min_length=1, description="Tool call identity displayed to the operator.")
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="Frozen payload digest displayed.")
    authorization_fingerprint: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="Authorization fingerprint displayed."
    )
    approved: bool = Field(description="Whether the operator explicitly approved this exact request.")
    decision_reason: ConfirmationReason = Field(description="Why the confirmation request was settled.")

    @field_validator("confirmation_id")
    @classmethod
    def _require_confirmation_uuid4(cls, value: str) -> str:
        """Reject noncanonical confirmation identifiers."""
        confirmation_uuid: UUID = UUID(value)
        if confirmation_uuid.version != 4 or str(confirmation_uuid) != value:
            raise ValueError("confirmation_id must be a canonical UUID4")
        return value

    @model_validator(mode="after")
    def _require_approval_reason(self) -> "ApprovalResultDAO":
        """Bind approved results only to an explicit user approval."""
        if self.approved and self.decision_reason != "user_approved":
            raise ValueError("approved requires user_approved")
        return self


@runtime_checkable
class ConnectorConfirmationGate(Protocol):
    """Accept or deny one complete preview and support cancellation of owned waiters."""

    @property
    def is_interactive(self) -> bool:
        """Report whether this gate can obtain a live human decision."""
        ...

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Await a decision bound to the request's call, payload and authorization."""
        ...

    async def cancel_all(self, *, reason: str) -> None:
        """Invalidate active and queued requests without approving any of them."""
        ...

    async def close(self) -> None:
        """Seal this gate and settle its owned confirmation requests."""
        ...


class HeadlessFailClosedConfirmationGate:
    """Deny confirmation requests when no interactive operator can approve them."""

    @property
    def is_interactive(self) -> bool:
        """Report that headless execution cannot collect operator approval."""
        return False

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Return a typed denial without opening a UI or performing external work."""
        return ApprovalResultDAO(
            confirmation_id=request.confirmation_id,
            tool_call_id=request.tool_call_id,
            payload_sha256=request.payload_sha256,
            authorization_fingerprint=request.authorization_fingerprint,
            approved=False,
            decision_reason="headless_unavailable",
        )

    async def cancel_all(self, *, reason: str) -> None:
        """Remain inert because this gate owns no waiting tasks."""
        return None

    async def close(self) -> None:
        """Remain inert because this gate owns no external resources."""
        return None


class ConfirmationGateHolder:
    """Share a replaceable confirmation gate with tools already bound into an agent."""

    def __init__(self, *, gate: Optional[ConnectorConfirmationGate] = None) -> None:
        """Start with an injected interactive gate or a fail-closed headless gate."""
        self._gate: ConnectorConfirmationGate = (
            gate if gate is not None else HeadlessFailClosedConfirmationGate()
        )
        self._gate_lock: asyncio.Lock = asyncio.Lock()

    @property
    def current(self) -> ConnectorConfirmationGate:
        """Return the live gate currently shared by all bound connector tools."""
        return self._gate

    def set_gate(self, *, gate: Optional[ConnectorConfirmationGate]) -> None:
        """Replace the active gate; ``None`` immediately restores headless denial."""
        self._gate = gate if gate is not None else HeadlessFailClosedConfirmationGate()

    async def cancel_all(self, *, reason: str) -> None:
        """Cancel the current gate's owned active and queued requests."""
        async with self._gate_lock:
            await self._gate.cancel_all(reason=reason)

    async def close(self) -> None:
        """Close the current gate and retire its pending confirmation work."""
        async with self._gate_lock:
            await self._gate.close()
