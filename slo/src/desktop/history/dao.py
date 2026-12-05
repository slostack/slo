"""Allowlisted history view DAOs for the desktop app (113.a.2.1 §4.2, §4.3, §5.3).

``HistoryEventViewDAO`` is the only shape of a history event that leaves the helper.
It is a projection: fields that are not listed below (provider message extensions,
raw metadata, model name, workdir) are never copied, so they cannot reach the renderer.

Persisted ``assistant_delta`` kinds (``payload.delta_kind``), recorded by
``SloAgentSession``'s runtime handler from the normalized chunk stream:
``thinking_start``, ``thinking_delta``, ``thinking_end``, ``text_start``, ``text_delta``,
``text_end``. ``thinking_*`` is reasoning; ``text_*`` is the answer. The ``*_end`` markers
carry the whole block in ``content``; they are not copied as text (see ``_view_text``).
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal, Optional, TypeGuard, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from config.logger import log_warning
from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
    SlashCommandStatus,
)
from src.desktop.protocol import DesktopErrorDAO

__all__ = [
    "DESKTOP_EVENT_KINDS",
    "DesktopEventKind",
    "EditPairDAO",
    "HistoryEventViewDAO",
    "HistoryFollowUpdateDAO",
    "HistoryPageDAO",
    "SessionActivity",
    "TOOL_FILE_CHANGES_PER_PAGE_MAX_BYTES",
    "TOOL_FILE_CHANGE_MAX_BYTES",
    "TOOL_INPUT_PREVIEW_MAX_CHARS",
    "TOOL_OUTPUT_MAX_CHARS",
    "TOOL_OUTPUT_TRUNCATED_SUFFIX",
    "ToolFileChangeBudget",
    "ToolFileChangeDAO",
]

DesktopEventKind = Literal[
    "user_message",
    "steering_message",
    "assistant_delta",
    "assistant_message",
    "tool_call",
    "tool_output_update",
    "tool_result",
    "run_started",
    "run_completed",
    "run_failed",
    "run_aborted",
    "workflow_update",
    "slash_command",
    "slash_command_started",
    "session_settings_changed",
]
"""History kinds the renderer can show. Every other persisted kind is skipped but still advances the cursor."""

DESKTOP_EVENT_KINDS: frozenset[str] = frozenset(get_args(DesktopEventKind))

SessionActivity = Literal["working", "idle", "unknown"]

TOOL_INPUT_PREVIEW_MAX_CHARS: int = 2_000
TOOL_OUTPUT_MAX_CHARS: int = 65_536
TOOL_OUTPUT_TRUNCATED_SUFFIX: str = "…[truncated]"
"""Appended after a tool output cut at TOOL_OUTPUT_MAX_CHARS; the cut text is not marked otherwise."""

TOOL_FILE_CHANGE_MAX_BYTES: int = 131_072
"""Largest UTF-8 size of path + every old/new text + content of one edit or write that is sent whole."""

TOOL_FILE_CHANGES_PER_PAGE_MAX_BYTES: int = 393_216
"""UTF-8 budget of all tool file changes in one page; later ones are sent without their change.

A page's window is at most 1 MiB, so with this budget a page frame stays well under ``MAX_FRAME_BYTES``.
"""

_TOOL_OUTPUT_KINDS: frozenset[str] = frozenset({"tool_result", "tool_output_update"})
_SLASH_COMMAND_STATUSES: frozenset[str] = frozenset(get_args(SlashCommandStatus))


class EditPairDAO(BaseModel):
    """One exact-text replacement of an ``edit`` call."""

    model_config = ConfigDict(frozen=True)

    old_text: str = Field(description="Text the agent asked to replace.")
    new_text: str = Field(description="Replacement text.")


class ToolFileChangeDAO(BaseModel):
    """The file change of an ``edit`` or ``write`` tool call, whole, for the desktop diff view (114 §4.5).

    The helper is the one module that knows the tool schemas, so it alone decides which tool
    calls are file changes. ``tool_input_preview`` stays as it was; this field travels beside it.
    """

    model_config = ConfigDict(frozen=True)

    operation: Literal["edit", "write"] = Field(description="Which tool made the call.")
    path: str = Field(min_length=1, description="Path exactly as the agent wrote it (relative or absolute).")
    edits: list[EditPairDAO] = Field(default_factory=list, description="Edit pairs; empty for write.")
    content: Optional[str] = Field(default=None, description="Full new content for write; None for edit.")

    @property
    def byte_size(self) -> int:
        """UTF-8 bytes of the path and every text; the unit of both size caps."""
        texts: list[str] = [
            self.path,
            *(text for pair in self.edits for text in (pair.old_text, pair.new_text)),
        ]
        if self.content is not None:
            texts.append(self.content)
        return sum(len(text.encode("utf-8")) for text in texts)

    @classmethod
    def from_tool_call(
        cls, *, tool_name: Optional[str], tool_input: Optional[dict[str, Any]], session_id: str
    ) -> Optional[ToolFileChangeDAO]:
        """Return the change of an ``edit`` or ``write`` call, or None.

        WHAT: Reads the stored tool input with the tools' own field names (``oldText``,
            ``newText``) and keeps it whole, without coercing any value.
        WHO: ``HistoryEventViewDAO.from_event`` for ``tool_call`` events.
        WHEN: On each page read and follow tick. Never raises: anything it cannot read gives
            None, and the renderer falls back to the input preview.

        Args:
            tool_name (Optional[str]): Stored tool name; only ``edit`` and ``write`` produce a change.
            tool_input (Optional[dict[str, Any]]): Stored tool input.
            session_id (str): Session of the event, for the warning when a change is too large.

        Returns:
            Optional[ToolFileChangeDAO]: The change; None for another tool, a malformed input, or a
            change over TOOL_FILE_CHANGE_MAX_BYTES.
        """
        change: Optional[ToolFileChangeDAO] = _parse_tool_file_change(
            tool_name=tool_name, tool_input=tool_input
        )
        if change is None or change.byte_size <= TOOL_FILE_CHANGE_MAX_BYTES:
            return change
        log_warning(msg="desktop_tool_file_change_omitted", session_id=session_id, reason="over_cap")
        return None


class ToolFileChangeBudget:
    """The page budget of tool file changes (114 §4.5): one page carries at most 384 KiB of them."""

    @classmethod
    def omit_changes_over_budget(
        cls, *, views: list[HistoryEventViewDAO], session_id: str
    ) -> list[HistoryEventViewDAO]:
        """Return the page's views with every change that no longer fits the budget removed.

        WHAT: Walks the views in page order and keeps each change while the budget lasts; a change
            that does not fit is dropped (its view and preview stay), and a later smaller one may still fit.
        WHO: ``SessionHistoryReader`` where it builds a page.
        WHEN: Once per page, for reads and follow ticks alike.

        Args:
            views (list[HistoryEventViewDAO]): Shown views in rising sequence order.
            session_id (str): Session of the page, for the omission warning.

        Returns:
            list[HistoryEventViewDAO]: The same views, in order, some without their change.
        """
        remaining_bytes: int = TOOL_FILE_CHANGES_PER_PAGE_MAX_BYTES
        budgeted: list[HistoryEventViewDAO] = []
        for view in views:
            change: Optional[ToolFileChangeDAO] = view.tool_file_change
            if change is not None and change.byte_size > remaining_bytes:
                log_warning(
                    msg="desktop_tool_file_change_omitted", session_id=session_id, reason="page_budget"
                )
                view = view.model_copy(update={"tool_file_change": None})
            elif change is not None:
                remaining_bytes -= change.byte_size
            budgeted.append(view)
        return budgeted


class _EditPairInputDAO(BaseModel):
    """One item of the stored ``edit`` input; other keys are ignored, as ``EditOperationDAO`` does."""

    model_config = ConfigDict(extra="ignore")

    oldText: StrictStr
    newText: StrictStr


class _EditInputDAO(BaseModel):
    """The stored ``edit`` input, read strictly: a wrong type is no change, not a coerced one."""

    model_config = ConfigDict(extra="ignore")

    path: StrictStr = Field(min_length=1)
    edits: list[_EditPairInputDAO] = Field(min_length=1)


class _WriteInputDAO(BaseModel):
    """The stored ``write`` input, read strictly."""

    model_config = ConfigDict(extra="ignore")

    path: StrictStr = Field(min_length=1)
    content: StrictStr


def _parse_tool_file_change(
    *, tool_name: Optional[str], tool_input: Optional[dict[str, Any]]
) -> Optional[ToolFileChangeDAO]:
    """Read a stored tool input as a file change, before any size cap.

    Args:
        tool_name (Optional[str]): Stored tool name.
        tool_input (Optional[dict[str, Any]]): Stored tool input.

    Returns:
        Optional[ToolFileChangeDAO]: The change, or None for another tool or an input of the wrong shape.
    """
    if tool_input is None:
        return None
    try:
        if tool_name == "edit":
            edit_input: _EditInputDAO = _EditInputDAO.model_validate(tool_input)
            edits: list[EditPairDAO] = [
                EditPairDAO(old_text=pair.oldText, new_text=pair.newText) for pair in edit_input.edits
            ]
            return ToolFileChangeDAO(operation="edit", path=edit_input.path, edits=edits, content=None)
        if tool_name == "write":
            write_input: _WriteInputDAO = _WriteInputDAO.model_validate(tool_input)
            return ToolFileChangeDAO(
                operation="write", path=write_input.path, edits=[], content=write_input.content
            )
    except ValidationError:
        return None
    return None


class HistoryEventViewDAO(BaseModel):
    """A safe, allowlisted copy of one history event, as the renderer receives it."""

    model_config = ConfigDict(frozen=True)

    event_id: str = Field(description="Event id from the history store.")
    sequence: int = Field(ge=1, description="Store-assigned sequence; rises within one session.")
    turn_id: Optional[str] = Field(description="Turn the event belongs to, when known.")
    iteration: int = Field(ge=0, description="ReAct iteration counter of the event.")
    kind: DesktopEventKind = Field(description="Event kind; see DesktopEventKind.")
    recorded_at: datetime = Field(description="UTC time the event was built.")
    text: Optional[str] = Field(description="Message text or one answer/reasoning delta; None otherwise.")
    delta_kind: Optional[str] = Field(description="Persisted assistant delta kind, such as text_delta.")
    block_id: Optional[str] = Field(description="Content block the delta belongs to.")
    tool_name: Optional[str] = Field(description="Tool name for tool events.")
    tool_call_id: Optional[str] = Field(description="Tool call id that pairs a call with its result.")
    tool_input_preview: Optional[str] = Field(
        description="JSON of the tool input, cut to TOOL_INPUT_PREVIEW_MAX_CHARS characters."
    )
    tool_output: Optional[str] = Field(
        description="Tool output, cut to TOOL_OUTPUT_MAX_CHARS characters with a truncation suffix."
    )
    error_message: Optional[str] = Field(description="Safe error text for failed results and runs.")
    channel_message_id: Optional[str] = Field(
        description="Channel row id of a user message or slash command, from its metadata; None otherwise."
    )
    result_text: Optional[str] = Field(description="Result text of a slash_command; None for other kinds.")
    command_status: Optional[SlashCommandStatus] = Field(
        description="Outcome of a slash_command (completed, refused or failed); None for other kinds."
    )
    restore_draft: Optional[str] = Field(
        description="Text the composer should be refilled with after a slash_command; None otherwise."
    )
    previous_model_name: Optional[str] = Field(
        description="Model before a session_settings_changed event; None for other kinds."
    )
    previous_reasoning_level: Optional[str] = Field(
        description="Reasoning level before a session_settings_changed event; None for other kinds."
    )
    model_name: Optional[str] = Field(
        description="Model after a session_settings_changed event; None for other kinds."
    )
    reasoning_level: Optional[str] = Field(
        description="Reasoning level after a session_settings_changed event; None for other kinds."
    )
    tool_file_change: Optional[ToolFileChangeDAO] = Field(
        description="Whole edit or write of a tool_call (114 §4.5); None for other events, a too large change, "
        "or a change beyond the page budget."
    )

    @classmethod
    def from_event(cls, *, event: SessionHistoryEventDAO) -> Optional[HistoryEventViewDAO]:
        """Project one stored event, or return None when its kind is not shown.

        WHAT: Copies only the allowlisted fields and cuts large tool text.
        WHO: Called by SessionHistoryReader for every event in a window.
        WHEN: On each page read and each follow tick, after the window is decoded.

        Args:
            event (SessionHistoryEventDAO): Event decoded from events.jsonl.

        Returns:
            Optional[HistoryEventViewDAO]: The view, or None for a kind the renderer does not show.
        """
        kind: HistoryEventKind = event.kind
        if not _is_desktop_event_kind(kind):
            return None
        payload: SessionHistoryEventPayloadDAO = event.payload
        return cls(
            event_id=event.event_id,
            sequence=event.sequence,
            turn_id=event.turn_id,
            iteration=event.iteration,
            kind=kind,
            recorded_at=event.recorded_at,
            text=_view_text(event=event),
            delta_kind=payload.delta_kind,
            block_id=payload.block_id,
            tool_name=payload.tool_name,
            tool_call_id=payload.tool_call_id,
            tool_input_preview=_tool_input_preview(tool_input=payload.tool_input),
            tool_output=_tool_output(event=event),
            error_message=payload.error_message,
            channel_message_id=_channel_message_id(metadata=payload.metadata),
            result_text=payload.message if kind == "slash_command" else None,
            command_status=_command_status(metadata=payload.metadata),
            restore_draft=_metadata_text(metadata=payload.metadata, key="restore_draft"),
            previous_model_name=_settings_line_text(
                kind=kind, metadata=payload.metadata, key="previous_model_name"
            ),
            previous_reasoning_level=_settings_line_text(
                kind=kind, metadata=payload.metadata, key="previous_reasoning_level"
            ),
            model_name=_settings_line_text(kind=kind, metadata=payload.metadata, key="model_name"),
            reasoning_level=_settings_line_text(kind=kind, metadata=payload.metadata, key="reasoning_level"),
            tool_file_change=_tool_file_change(event=event),
        )


class HistoryPageDAO(BaseModel):
    """One ordered page of history views for a session (113.a.2.1 §4.3)."""

    model_config = ConfigDict(frozen=True)

    session_id: str = Field(description="Session the page belongs to.")
    events: list[HistoryEventViewDAO] = Field(description="Shown events in rising sequence order.")
    last_sequence: int = Field(
        ge=0,
        description="Highest sequence seen in the window, including skipped kinds; never below after_sequence.",
    )
    revision: str = Field(description="Generation of the events file that produced the page.")
    earlier_omitted: bool = Field(
        description="True when the window was truncated and events between the caller's cursor and the page are missing."
    )


class HistoryFollowUpdateDAO(BaseModel):
    """One update of a follow subscription; ``kind`` is also the event name on the wire."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["history_events", "history_reset", "follow_failed"] = Field(
        description="history_events adds events; history_reset clears and applies a page; follow_failed ends the follow."
    )
    page: Optional[HistoryPageDAO] = Field(
        description="Events for history_events and history_reset; else None."
    )
    error: Optional[DesktopErrorDAO] = Field(description="Reason for follow_failed; else None.")

    @classmethod
    def events_applied(cls, *, page: HistoryPageDAO) -> HistoryFollowUpdateDAO:
        """Build an update that appends the page's events to what the renderer shows.

        Args:
            page (HistoryPageDAO): Events newer than the follow cursor.

        Returns:
            HistoryFollowUpdateDAO: A ``history_events`` update.
        """
        return cls(kind="history_events", page=page, error=None)

    @classmethod
    def reset_to(cls, *, page: HistoryPageDAO) -> HistoryFollowUpdateDAO:
        """Build an update that tells the renderer to clear its entries and apply the page.

        Args:
            page (HistoryPageDAO): The complete current window, from sequence 0.

        Returns:
            HistoryFollowUpdateDAO: A ``history_reset`` update.
        """
        return cls(kind="history_reset", page=page, error=None)

    @classmethod
    def failed(cls, *, error: DesktopErrorDAO) -> HistoryFollowUpdateDAO:
        """Build the single update that ends a follow with a safe reason.

        Args:
            error (DesktopErrorDAO): Stable code and UI-safe message.

        Returns:
            HistoryFollowUpdateDAO: A ``follow_failed`` update.
        """
        return cls(kind="follow_failed", page=None, error=error)


def _is_desktop_event_kind(kind: HistoryEventKind, /) -> TypeGuard[DesktopEventKind]:
    """Return whether a persisted kind is one the renderer shows.

    The parameter is positional-only because a TypeGuard must take a positional argument;
    keyword calls do not narrow the caller's type.

    Args:
        kind (HistoryEventKind): Kind as persisted.

    Returns:
        TypeGuard[DesktopEventKind]: True narrows ``kind`` to the shown kinds.
    """
    return kind in DESKTOP_EVENT_KINDS


def _view_text(*, event: SessionHistoryEventDAO) -> Optional[str]:
    """Return the text a view carries for its event.

    An ``assistant_delta`` carries only its incremental ``delta``. Its ``*_end`` markers hold
    the full block in ``content``; copying that would make the renderer append the block twice.
    Every other kind uses ``content``.

    Args:
        event (SessionHistoryEventDAO): Event being projected.

    Returns:
        Optional[str]: The text, or None.
    """
    if event.kind == "assistant_delta":
        return event.payload.delta
    return event.payload.content


def _tool_input_preview(*, tool_input: Optional[dict[str, Any]]) -> Optional[str]:
    """Return the tool input as JSON cut to the preview budget.

    Args:
        tool_input (Optional[dict[str, Any]]): Tool arguments as stored.

    Returns:
        Optional[str]: JSON text of at most TOOL_INPUT_PREVIEW_MAX_CHARS characters, or None.
    """
    if tool_input is None:
        return None
    rendered: str = json.dumps(tool_input, ensure_ascii=False, default=str)
    return rendered[:TOOL_INPUT_PREVIEW_MAX_CHARS]


def _tool_file_change(*, event: SessionHistoryEventDAO) -> Optional[ToolFileChangeDAO]:
    """Return the file change of a ``tool_call`` event; None for every other kind.

    Args:
        event (SessionHistoryEventDAO): Event being projected.

    Returns:
        Optional[ToolFileChangeDAO]: The change, or None.
    """
    if event.kind != "tool_call":
        return None
    return ToolFileChangeDAO.from_tool_call(
        tool_name=event.payload.tool_name, tool_input=event.payload.tool_input, session_id=event.session_id
    )


def _tool_output(*, event: SessionHistoryEventDAO) -> Optional[str]:
    """Return a tool result or live output snapshot cut to the output budget.

    ``tool_result`` stores its text in ``tool_output``; ``tool_output_update`` stores its
    snapshot in ``content``. Anything longer than TOOL_OUTPUT_MAX_CHARS keeps its first
    characters and ends with TOOL_OUTPUT_TRUNCATED_SUFFIX.

    Args:
        event (SessionHistoryEventDAO): Event being projected.

    Returns:
        Optional[str]: The output text, or None for kinds that carry no output.
    """
    if event.kind not in _TOOL_OUTPUT_KINDS:
        return None
    output: Optional[str] = (
        event.payload.tool_output if event.payload.tool_output is not None else event.payload.content
    )
    if output is None or len(output) <= TOOL_OUTPUT_MAX_CHARS:
        return output
    return output[:TOOL_OUTPUT_MAX_CHARS] + TOOL_OUTPUT_TRUNCATED_SUFFIX


def _channel_message_id(*, metadata: dict[str, Any]) -> Optional[str]:
    """Return the channel row id stored with a user message, when it is a string.

    Args:
        metadata (dict[str, Any]): Raw payload metadata; only this one key is read.

    Returns:
        Optional[str]: The channel message id, or None.
    """
    return _metadata_text(metadata=metadata, key="channel_message_id")


def _metadata_text(*, metadata: dict[str, Any], key: str) -> Optional[str]:
    """Return one metadata value when it is a string.

    Args:
        metadata (dict[str, Any]): Raw payload metadata; only ``key`` is read.
        key (str): Metadata key to read.

    Returns:
        Optional[str]: The string value, or None when absent or not a string.
    """
    value: Any = metadata.get(key)
    return value if isinstance(value, str) else None


def _settings_line_text(*, kind: HistoryEventKind, metadata: dict[str, Any], key: str) -> Optional[str]:
    """Return one settings value for a ``session_settings_changed`` event, else None.

    Args:
        kind (HistoryEventKind): Kind of the event being projected.
        metadata (dict[str, Any]): Raw payload metadata; only ``key`` is read.
        key (str): Metadata key to read.

    Returns:
        Optional[str]: The string value for a settings line; None for every other kind.
    """
    if kind != "session_settings_changed":
        return None
    return _metadata_text(metadata=metadata, key=key)


def _command_status(*, metadata: dict[str, Any]) -> Optional[SlashCommandStatus]:
    """Return the slash command outcome when it is one of the known statuses.

    Args:
        metadata (dict[str, Any]): Raw payload metadata; only ``command_status`` is read.

    Returns:
        Optional[SlashCommandStatus]: The status, or None when absent or unrecognised.
    """
    value: Optional[str] = _metadata_text(metadata=metadata, key="command_status")
    if value is None or not _is_slash_command_status(value):
        return None
    return value


def _is_slash_command_status(value: str, /) -> TypeGuard[SlashCommandStatus]:
    """Return whether a stored status is one of the known slash command outcomes.

    The parameter is positional-only for the same reason as ``_is_desktop_event_kind``.

    Args:
        value (str): Status text read from metadata.

    Returns:
        TypeGuard[SlashCommandStatus]: True narrows ``value`` to a known status.
    """
    return value in _SLASH_COMMAND_STATUSES
