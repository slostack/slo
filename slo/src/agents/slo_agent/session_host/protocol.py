"""Control frames of the session host's stdio (113.a.2.4 §7.1).

One JSON object per line. The host writes ``ready``, ``owned_elsewhere``, ``failed`` and
``stopped`` to its stdout; the desktop writes ``shutdown`` to its stdin. Every frame carries
``protocol_version`` and ``frame``, and fields are snake_case on the wire.

The Electron side reads this shape in ``src/main/sessionHost/hostContract.ts`` of the
Slo Desktop repository (https://gitlab.com/slostack/slo-desktop). A change here needs the
matching change there, released together.
"""

from __future__ import annotations

from typing import Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.utils.json_line_stdio import FrameWriter

__all__ = [
    "HOST_FRAME_MAX_BYTES",
    "HOST_PROTOCOL_VERSION",
    "HostCommandFrameDAO",
    "HostCommandResultFrameDAO",
    "HostFailedFrameDAO",
    "HostFailureCode",
    "HostFrameWriter",
    "HostOwnedElsewhereFrameDAO",
    "HostReadyFrameDAO",
    "HostShutdownFrameDAO",
    "HostStopReason",
    "HostStoppedFrameDAO",
    "SessionHostStartOutcome",
    "parse_command_frame",
    "parse_shutdown_frame",
]

HOST_PROTOCOL_VERSION: Literal[1] = 1

HOST_FRAME_MAX_BYTES: int = 64 * 1024
"""Largest encoded host frame. Control frames are a few hundred bytes; this only bounds a bad write."""

HostFailureCode = Literal[
    "session_build_failed", "workdir_invalid", "session_not_found", "channel_unavailable"
]
"""Why a host could not start. The desktop adds its own codes; a host may not invent others."""

HostStopReason = Literal["shutdown_requested", "stdin_closed", "signal", "lease_lost"]
"""Why a started host stopped."""

HostCommandName = Literal["compact"]
HostCommandOutcome = Literal["completed", "unavailable", "failed"]


class HostFrameDAO(BaseModel):
    """Fields every host frame carries."""

    model_config = ConfigDict(frozen=True)

    protocol_version: Literal[1] = Field(default=1, description="Version of this control protocol.")


class HostReadyFrameDAO(HostFrameDAO):
    """The session is owned and its queue runs; prompts may be sent now."""

    frame: Literal["ready"] = Field(default="ready", description="Frame name.")
    session_id: str = Field(description="Canonical id of the session the host owns.")
    owner_id: str = Field(description="Owner id written into the session's owner.json lease.")


class HostOwnedElsewhereFrameDAO(HostFrameDAO):
    """Another Slo window owns the session, so this host did not start."""

    frame: Literal["owned_elsewhere"] = Field(default="owned_elsewhere", description="Frame name.")
    session_id: str = Field(description="Canonical id of the session another window owns.")


class HostFailedFrameDAO(HostFrameDAO):
    """The host could not start. Carries a stable code and a message safe to show."""

    frame: Literal["failed"] = Field(default="failed", description="Frame name.")
    code: HostFailureCode = Field(description="Stable reason the host did not start.")
    message: str = Field(description="Short, user-safe explanation. Never exception text.")


class HostStoppedFrameDAO(HostFrameDAO):
    """A started host has released its lease and closed its gateway."""

    frame: Literal["stopped"] = Field(default="stopped", description="Frame name.")
    reason: HostStopReason = Field(description="Why the host stopped.")


class HostShutdownFrameDAO(HostFrameDAO):
    """Main asks a started host to stop."""

    frame: Literal["shutdown"] = Field(default="shutdown", description="Frame name.")


class HostCommandFrameDAO(HostFrameDAO):
    """Main asks the authoritative host to perform one session command."""

    frame: Literal["command"] = Field(default="command", description="Frame name.")
    command_id: str = Field(min_length=1, description="Idempotency identity for this command request.")
    command: HostCommandName = Field(description="Command the host must perform.")


class HostCommandResultFrameDAO(HostFrameDAO):
    """The host's terminal result for one command request."""

    frame: Literal["command_result"] = Field(default="command_result", description="Frame name.")
    command_id: str = Field(min_length=1, description="Id of the completed command request.")
    command: HostCommandName = Field(description="Command that completed.")
    outcome: HostCommandOutcome = Field(description="Terminal command outcome.")
    message: str = Field(description="User-safe command feedback.")


SessionHostStartOutcome = Union[HostReadyFrameDAO, HostOwnedElsewhereFrameDAO, HostFailedFrameDAO]
"""What ``SessionHost.start`` reports. The same frame it has already written to stdout."""


def parse_shutdown_frame(*, line: bytes) -> Optional[HostShutdownFrameDAO]:
    """Parse one stdin line as a shutdown frame, or return None.

    Args:
        line (bytes): One line read from the host's stdin, including its newline.

    Returns:
        Optional[HostShutdownFrameDAO]: The shutdown frame, or None for another frame.
    """
    try:
        return HostShutdownFrameDAO.model_validate_json(line)
    except ValidationError:
        return None


def parse_command_frame(*, line: bytes) -> Optional[HostCommandFrameDAO]:
    """Parse one stdin line as a session command, or return None.

    Args:
        line (bytes): One line read from the host's stdin, including its newline.

    Returns:
        Optional[HostCommandFrameDAO]: The command frame, or None for another frame.
    """
    try:
        return HostCommandFrameDAO.model_validate_json(line)
    except ValidationError:
        return None


class HostFrameWriter:
    """Writes the host's frames to its protocol stdout, one JSON object per line.

    WHAT: Builds each §7.1 frame by name and writes it through the shared stdio
        ``FrameWriter`` (src/utils/json_line_stdio.py), which owns the stdout reservation and the writer lock.
    WHO: ``SessionHost`` writes every frame through it; the CLI builds the one instance
        for the process at startup. Tests bind it to a file descriptor instead.
    WHEN: ``write_ready``, ``write_owned_elsewhere`` and ``write_failed`` during ``start``;
        ``write_command_result`` once per command frame after ``ready``; ``write_stopped``
        during ``shutdown``.
    """

    def __init__(self, *, frame_writer: FrameWriter) -> None:
        """Bind the frame writer to the descriptor that carries the protocol.

        Args:
            frame_writer (FrameWriter): Writer on the reserved protocol descriptor.
        """
        self._frame_writer: FrameWriter = frame_writer

    @classmethod
    def for_process_stdout(cls) -> HostFrameWriter:
        """Reserve this process's stdout for frames and send every other write to stderr.

        Returns:
            HostFrameWriter: Writer on the reserved stdout descriptor.
        """
        return cls(frame_writer=FrameWriter.for_process_stdout(max_line_bytes=HOST_FRAME_MAX_BYTES))

    async def write_ready(self, *, session_id: str, owner_id: str) -> HostReadyFrameDAO:
        """Write ``ready`` once the lease is held and the queue is running.

        Args:
            session_id (str): The session the host owns.
            owner_id (str): The lease's owner id.

        Returns:
            HostReadyFrameDAO: The frame that was written.
        """
        frame: HostReadyFrameDAO = HostReadyFrameDAO(session_id=session_id, owner_id=owner_id)
        await self._frame_writer.write(frame=frame)
        return frame

    async def write_owned_elsewhere(self, *, session_id: str) -> HostOwnedElsewhereFrameDAO:
        """Write ``owned_elsewhere`` when another window holds the session's lease.

        Args:
            session_id (str): The session another window owns.

        Returns:
            HostOwnedElsewhereFrameDAO: The frame that was written.
        """
        frame: HostOwnedElsewhereFrameDAO = HostOwnedElsewhereFrameDAO(session_id=session_id)
        await self._frame_writer.write(frame=frame)
        return frame

    async def write_failed(self, *, code: HostFailureCode, message: str) -> HostFailedFrameDAO:
        """Write ``failed`` when the host cannot start.

        Args:
            code (HostFailureCode): Stable reason.
            message (str): User-safe explanation.

        Returns:
            HostFailedFrameDAO: The frame that was written.
        """
        frame: HostFailedFrameDAO = HostFailedFrameDAO(code=code, message=message)
        await self._frame_writer.write(frame=frame)
        return frame

    async def write_command_result(
        self,
        *,
        command_id: str,
        command: HostCommandName,
        outcome: HostCommandOutcome,
        message: str,
    ) -> HostCommandResultFrameDAO:
        """Write the terminal feedback for one session command.

        Args:
            command_id (str): Idempotency identity supplied by main.
            command (HostCommandName): Command executed by this host.
            outcome (HostCommandOutcome): Completed, unavailable, or failed outcome.
            message (str): User-safe feedback.

        Returns:
            HostCommandResultFrameDAO: The frame that was written.
        """
        frame: HostCommandResultFrameDAO = HostCommandResultFrameDAO(
            command_id=command_id,
            command=command,
            outcome=outcome,
            message=message,
        )
        await self._frame_writer.write(frame=frame)
        return frame

    async def write_stopped(self, *, reason: HostStopReason) -> None:
        """Write ``stopped`` after the lease is released and the gateway is closed.

        Args:
            reason (HostStopReason): Why the host stopped.
        """
        await self._frame_writer.write(frame=HostStoppedFrameDAO(reason=reason))
