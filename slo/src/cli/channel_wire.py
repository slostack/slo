"""Read-only channel wire views and stdout presentation for the CLI."""

from __future__ import annotations

from datetime import datetime
from collections.abc import Mapping
from typing import Literal, Optional, Protocol
from uuid import UUID

import typer
from pydantic import BaseModel, ConfigDict, Field

from src.channels.dao import ChannelMessageDAO, MessageType, ParticipantDAO
from src.channels.host import describe_agent

ChannelJsonErrorCode = Literal[
    "unknown_agent", "recipient_closed", "timeout", "cancelled", "queue_unavailable", "internal_error"
]
ChannelSendStatus = Literal["queued", "accepted", "replied", "timeout", "cancelled", "error"]


class ChannelJsonErrorDAO(BaseModel):
    """A stable, safe failure description."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    code: ChannelJsonErrorCode = Field(description="Stable machine code.")
    message: str = Field(description="Fixed safe human sentence.")


class ChannelAgentViewDAO(BaseModel):
    """An open agent in the discovery output."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: UUID = Field(description="Full agent session identifier.")
    name: str = Field(description="Display name.")
    status: Literal["open", "closed"] = Field(description="Current participant status.")
    last_seen_at: datetime = Field(description="Latest UTC heartbeat.")

    @classmethod
    def from_participant(cls, *, participant: ParticipantDAO) -> "ChannelAgentViewDAO":
        """Project a stored participant without changing it."""
        return cls(
            session_id=participant.id,
            name=participant.name,
            status=participant.status,
            last_seen_at=participant.last_seen_at,
        )


IntermediateAvailability = Literal["available", "unavailable"]
IntermediateUnavailableReason = Literal[
    "not_accepted",
    "cancelled",
    "history_unavailable",
    "history_empty",
    "no_anchor",
    "ambiguous_anchor",
    "truncated",
    "steering_turn_shared",
    "slash_command",
    "turn_not_terminal",
    "retry_link_unproven",
]
IntermediateToolEventKind = Literal["tool_call", "tool_output_update", "tool_result"]


class IntermediateToolEventDAO(BaseModel):
    """Safe identity fields of one attributed tool event."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    event_id: str = Field(description="History event identifier.")
    turn_id: str = Field(description="Anchored turn identifier.")
    sequence: int = Field(description="History order.")
    recorded_at: datetime = Field(description="UTC event time.")
    kind: IntermediateToolEventKind = Field(description="Tool event kind.")
    tool_name: Optional[str] = Field(description="Tool name, if present.")
    tool_call_id: Optional[str] = Field(description="Tool call identifier, if present.")


class IntermediateObservationDAO(BaseModel):
    """One post-turn attribution verdict; unavailable never means no tools ran."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    availability: IntermediateAvailability = Field(description="Whether ownership is proven.")
    reason: Optional[IntermediateUnavailableReason] = Field(description="Unavailability reason.")
    anchor_kind: Optional[Literal["user_message", "steering_message"]] = Field(description="Anchor kind.")
    events: list[IntermediateToolEventDAO] = Field(description="Safe tool identities; empty if unavailable.")


Intermediates = Optional[Mapping[UUID, Optional[IntermediateObservationDAO]]]


class ChannelMessageViewDAO(BaseModel):
    """All stored channel row fields with unambiguous identifier names."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    message_id: UUID = Field(description="Stored row identifier.")
    session_id: UUID = Field(description="Conversation session identifier.")
    message_index: int = Field(description="Order within the conversation.")
    message_type: MessageType = Field(description="Message kind.")
    message_contents: str = Field(description="Stored text.")
    sender_id: UUID = Field(description="Sender identifier.")
    sender_name: str = Field(description="Sender name at send time.")
    recipient_id: UUID = Field(description="Recipient identifier.")
    recipient_name: str = Field(description="Recipient name at send time.")
    in_reply_to_id: Optional[UUID] = Field(description="Answered row, if any.")
    channel_id: Optional[UUID] = Field(description="Origin channel, if any.")
    coalesce_key: Optional[str] = Field(description="Coalescing key, if any.")
    sent_at: datetime = Field(description="Sender's UTC time.")
    created_at: datetime = Field(description="Insert UTC time.")
    accepted_at: Optional[datetime] = Field(description="Acceptance UTC time, if any.")
    forced_at: Optional[datetime] = Field(description="Force UTC time, if any.")
    cancelled_at: Optional[datetime] = Field(description="Cancellation UTC time, if any.")
    cancel_reason: Optional[str] = Field(description="Stored cancellation reason, if any.")
    intermediate: Optional[IntermediateObservationDAO] = Field(
        default=None, description="Safe tool snapshot."
    )

    @classmethod
    def from_message(
        cls, *, message: ChannelMessageDAO, intermediate: Optional[IntermediateObservationDAO] = None
    ) -> "ChannelMessageViewDAO":
        """Copy every stored field, renaming only the two ambiguous identifiers."""
        values = message.model_dump()
        values["message_id"] = values.pop("id")
        values["session_id"] = values.pop("agent_session_id")
        values["intermediate"] = intermediate
        return cls.model_validate(values)


class ChannelAgentsResultDAO(BaseModel):
    """One agents command result."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal[1] = Field(default=1, description="Wire version.")
    agents: list[ChannelAgentViewDAO] = Field(description="Open agents, newest first.")
    error: Optional[ChannelJsonErrorDAO] = Field(description="Failure, if any.")


class ChannelSendResultDAO(BaseModel):
    """One send command outcome."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal[1] = Field(default=1, description="Wire version.")
    status: ChannelSendStatus = Field(description="Observed outcome.")
    message: Optional[ChannelMessageViewDAO] = Field(description="Inserted row, if any.")
    reply: Optional[ChannelMessageViewDAO] = Field(description="Read reply, if any.")
    error: Optional[ChannelJsonErrorDAO] = Field(description="Failure, if any.")


class ChannelFollowMessageLineDAO(BaseModel):
    """One printed conversation snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal[1] = Field(default=1, description="Wire version.")
    kind: Literal["message"] = Field(default="message", description="Line kind.")
    message: ChannelMessageViewDAO = Field(description="Stored row at print time.")


class ChannelFollowClosedLineDAO(BaseModel):
    """The followed agent has finished."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal[1] = Field(default=1, description="Wire version.")
    kind: Literal["agent_closed"] = Field(default="agent_closed", description="Line kind.")
    session_id: UUID = Field(description="Followed session identifier.")


class ChannelFollowErrorLineDAO(BaseModel):
    """Terminal follow error line."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal[1] = Field(default=1, description="Wire version.")
    kind: Literal["error"] = Field(default="error", description="Line kind.")
    error: ChannelJsonErrorDAO = Field(description="Failure reason.")


class ChannelConsole(Protocol):
    """Command-local stdout owner; never reads a gateway or writes stderr."""

    def show_agents(self, *, agents: list[ParticipantDAO], now: datetime) -> None: ...
    def show_queued(
        self, *, sent: ChannelMessageDAO, forced: bool, intermediates: Intermediates = None
    ) -> None: ...
    def show_accepted(self, *, accepted: ChannelMessageDAO, intermediates: Intermediates = None) -> None: ...
    def show_reply_received(self, *, reply: ChannelMessageDAO) -> None: ...
    def show_replied(
        self, *, sent: ChannelMessageDAO, reply: ChannelMessageDAO, intermediates: Intermediates = None
    ) -> None: ...
    def show_wait_ended(
        self,
        *,
        status: Literal["timeout", "cancelled"],
        sent: ChannelMessageDAO,
        error: ChannelJsonErrorDAO,
        intermediates: Intermediates = None,
    ) -> None: ...
    def show_failure(
        self,
        *,
        error: ChannelJsonErrorDAO,
        sent: Optional[ChannelMessageDAO],
        reply: Optional[ChannelMessageDAO],
        intermediates: Intermediates = None,
    ) -> None: ...
    def show_internal_failure(
        self,
        *,
        error: Exception,
        sent: Optional[ChannelMessageDAO],
        reply: Optional[ChannelMessageDAO],
        message: str,
        intermediates: Intermediates = None,
    ) -> None: ...
    def show_follow_row(self, *, row: ChannelMessageDAO, intermediates: Intermediates = None) -> None: ...
    def show_agent_closed(self, *, agent: ParticipantDAO) -> None: ...
    def finish(self, *, sent: ChannelMessageDAO, intermediates: Intermediates = None) -> None: ...


class TextChannelConsole:
    """Preserve the historical stdout, including reply-before-accept ordering."""

    def show_agents(self, *, agents: list[ParticipantDAO], now: datetime) -> None:
        """Print the original discovery lines."""
        if not agents:
            typer.echo("No open agents.")
        for agent in agents:
            typer.echo(describe_agent(agent=agent, now=now))

    def show_queued(
        self, *, sent: ChannelMessageDAO, forced: bool, intermediates: Intermediates = None
    ) -> None:
        """Print the original queued line."""
        typer.echo(
            f"sent  {str(sent.id)[:8]}  ({'forced' if forced else 'queued'}, index {sent.message_index})"
        )

    def show_accepted(self, *, accepted: ChannelMessageDAO, intermediates: Intermediates = None) -> None:
        """Print the original acceptance line."""
        typer.echo(f"accepted {str(accepted.id)[:8]}")

    def show_reply_received(self, *, reply: ChannelMessageDAO) -> None:
        """Print the reply before the caller accepts it."""
        typer.echo(f"reply {str(reply.id)[:8]}  {reply.message_contents}")

    def show_replied(
        self, *, sent: ChannelMessageDAO, reply: ChannelMessageDAO, intermediates: Intermediates = None
    ) -> None:
        """The reply was already printed when received."""

    def show_wait_ended(
        self,
        *,
        status: Literal["timeout", "cancelled"],
        sent: ChannelMessageDAO,
        error: ChannelJsonErrorDAO,
        intermediates: Intermediates = None,
    ) -> None:
        """Wait failures have no text stdout."""

    def show_failure(
        self,
        *,
        error: ChannelJsonErrorDAO,
        sent: Optional[ChannelMessageDAO],
        reply: Optional[ChannelMessageDAO],
        intermediates: Intermediates = None,
    ) -> None:
        """Failures have no text stdout."""

    def show_internal_failure(
        self,
        *,
        error: Exception,
        sent: Optional[ChannelMessageDAO],
        reply: Optional[ChannelMessageDAO],
        message: str,
        intermediates: Intermediates = None,
    ) -> None:
        """Keep the original uncaught exception type in text mode."""
        raise error

    def show_follow_row(self, *, row: ChannelMessageDAO, intermediates: Intermediates = None) -> None:
        """Print the original conversation line."""
        flags: list[str] = [row.message_type]
        if row.forced_at is not None:
            flags.append("forced")
        if row.cancelled_at is not None:
            flags.append(f"cancelled: {row.cancel_reason}")
        stamp: str = row.created_at.strftime("%H:%M:%S")
        typer.echo(
            f"#{row.message_index} {stamp} {row.sender_name} → {row.recipient_name} [{', '.join(flags)}] {row.message_contents}"
        )

    def show_agent_closed(self, *, agent: ParticipantDAO) -> None:
        """Print the original closure marker."""
        typer.echo(f"— {agent.name} finished —")

    def finish(self, *, sent: ChannelMessageDAO, intermediates: Intermediates = None) -> None:
        """The queued text line was already printed."""


class JsonChannelConsole:
    """Emit one versioned object per completed outcome or follow event."""

    def __init__(self, *, command: Literal["agents", "send", "follow"]) -> None:
        """Select the command-specific failure shape."""
        self._command = command
        self._reply: Optional[ChannelMessageDAO] = None

    def show_agents(self, *, agents: list[ParticipantDAO], now: datetime) -> None:
        """Print one discovery object."""
        typer.echo(
            ChannelAgentsResultDAO(
                agents=[ChannelAgentViewDAO.from_participant(participant=a) for a in agents], error=None
            ).model_dump_json()
        )

    def _send_result(
        self,
        *,
        status: ChannelSendStatus,
        sent: Optional[ChannelMessageDAO],
        reply: Optional[ChannelMessageDAO] = None,
        error: Optional[ChannelJsonErrorDAO] = None,
        intermediates: Intermediates = None,
    ) -> None:
        """Serialize one send outcome without changing stored rows."""
        typer.echo(
            ChannelSendResultDAO(
                status=status,
                message=(
                    ChannelMessageViewDAO.from_message(
                        message=sent, intermediate=(intermediates or {}).get(sent.id)
                    )
                    if sent
                    else None
                ),
                reply=(
                    ChannelMessageViewDAO.from_message(
                        message=reply, intermediate=(intermediates or {}).get(reply.id)
                    )
                    if reply
                    else None
                ),
                error=error,
            ).model_dump_json()
        )

    def show_queued(
        self, *, sent: ChannelMessageDAO, forced: bool, intermediates: Intermediates = None
    ) -> None:
        """Defer output until the final send outcome."""

    def show_accepted(self, *, accepted: ChannelMessageDAO, intermediates: Intermediates = None) -> None:
        """Print accepted forced prompt."""
        self._send_result(status="accepted", sent=accepted, intermediates=intermediates)

    def show_reply_received(self, *, reply: ChannelMessageDAO) -> None:
        """Retain the read reply in case accepting it fails."""
        self._reply = reply

    def show_replied(
        self, *, sent: ChannelMessageDAO, reply: ChannelMessageDAO, intermediates: Intermediates = None
    ) -> None:
        """Print the successfully observed reply."""
        self._send_result(status="replied", sent=sent, reply=reply, intermediates=intermediates)

    def show_wait_ended(
        self,
        *,
        status: Literal["timeout", "cancelled"],
        sent: ChannelMessageDAO,
        error: ChannelJsonErrorDAO,
        intermediates: Intermediates = None,
    ) -> None:
        """Print a wait outcome that retains the inserted row."""
        self._send_result(status=status, sent=sent, error=error, intermediates=intermediates)

    def show_failure(
        self,
        *,
        error: ChannelJsonErrorDAO,
        sent: Optional[ChannelMessageDAO],
        reply: Optional[ChannelMessageDAO],
        intermediates: Intermediates = None,
    ) -> None:
        """Print the command-specific failure record."""
        if self._command == "agents":
            typer.echo(ChannelAgentsResultDAO(agents=[], error=error).model_dump_json())
        elif self._command == "follow":
            typer.echo(ChannelFollowErrorLineDAO(error=error).model_dump_json())
        else:
            self._send_result(
                status="error",
                sent=sent,
                reply=reply or self._reply,
                error=error,
                intermediates=intermediates,
            )

    def show_internal_failure(
        self,
        *,
        error: Exception,
        sent: Optional[ChannelMessageDAO],
        reply: Optional[ChannelMessageDAO],
        message: str,
        intermediates: Intermediates = None,
    ) -> None:
        """Render a safe error; the caller owns the stderr diagnostic."""
        self.show_failure(
            error=ChannelJsonErrorDAO(code="internal_error", message=message),
            sent=sent,
            reply=reply,
            intermediates=intermediates,
        )

    def show_follow_row(self, *, row: ChannelMessageDAO, intermediates: Intermediates = None) -> None:
        """Print one snapshot line."""
        typer.echo(
            ChannelFollowMessageLineDAO(
                message=ChannelMessageViewDAO.from_message(
                    message=row, intermediate=(intermediates or {}).get(row.id)
                )
            ).model_dump_json()
        )

    def show_agent_closed(self, *, agent: ParticipantDAO) -> None:
        """Print one terminal closure line."""
        typer.echo(ChannelFollowClosedLineDAO(session_id=agent.id).model_dump_json())

    def finish(self, *, sent: ChannelMessageDAO, intermediates: Intermediates = None) -> None:
        """Report an inserted row as queued, not finished."""
        self._send_result(status="queued", sent=sent, intermediates=intermediates)
