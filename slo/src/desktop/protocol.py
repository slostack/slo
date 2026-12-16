"""Wire protocol between Electron main and ``slo desktop-helper`` (113.a.2.1 §6.1, 113.a.2.2 §6.1).

One JSON object per line, UTF-8, at most ``MAX_FRAME_BYTES`` per line. This module is
the only owner of the wire shape: later slices extend it, they never add parallel types.

Frames::

    Request   { protocol_version: 1, request_id, operation, payload }
    Response  { protocol_version: 1, request_id, outcome: "ok" | "error", payload?, error? }
    Event     { protocol_version: 1, subscription_id, event, payload }
"""

from __future__ import annotations

from typing import Any, Literal, Optional, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.agents.model_catalog.dao import ReasoningLevel
from src.auth.credential_dao import ProviderName
from src.desktop.workspace.limits import OPEN_MAX_BYTES, PATH_MAX_CHARS, READ_CHUNK_MAX_BYTES, STAT_MAX_PATHS

__all__ = [
    "DESKTOP_HELPER_PROTOCOL_VERSION",
    "DESKTOP_PROTOCOL_VERSION",
    "MAX_FRAME_BYTES",
    "MAX_SUBSCRIPTIONS",
    "CancelProviderSignInPayloadDAO",
    "DesktopErrorCode",
    "DesktopErrorDAO",
    "DesktopEventFrameDAO",
    "DesktopOperation",
    "DesktopRequestDAO",
    "DesktopRequestError",
    "DesktopResponseDAO",
    "FollowSessionHistoryPayloadDAO",
    "FollowStartedDAO",
    "GetPromptReceiptPayloadDAO",
    "GetSessionSettingsPayloadDAO",
    "GetSettingsReceiptPayloadDAO",
    "JsonObject",
    "LanguageServersStatusPayloadDAO",
    "NodeFileReadPayloadDAO",
    "ProjectFolderDeletePayloadDAO",
    "ProjectFolderDeletePreviewPayloadDAO",
    "ReadSessionHistoryPayloadDAO",
    "SessionHostShutdownPayloadDAO",
    "RequestSessionSettingsPayloadDAO",
    "SendPromptPayloadDAO",
    "SessionListDAO",
    "SessionDeletePayloadDAO",
    "SignInMethod",
    "StartProviderSignInPayloadDAO",
    "StopFollowingPayloadDAO",
    "SubmitAuthorizationResponsePayloadDAO",
    "EntryDisposal",
    "WorkspaceCreateFolderPayloadDAO",
    "WorkspaceDeletePayloadDAO",
    "WorkspaceRenamePayloadDAO",
    "WorkspaceGitStatusPayloadDAO",
    "WorkspaceHeadTextPayloadDAO",
    "WorkspaceListFilesPayloadDAO",
    "WorkspaceListPayloadDAO",
    "WorkspaceReadPayloadDAO",
    "WorkspaceStatPayloadDAO",
]

DESKTOP_PROTOCOL_VERSION: int = 1
DESKTOP_HELPER_PROTOCOL_VERSION: int = 1
"""Answer of ``slo --desktop-helper-protocol`` (113.a.2.11 §3): the helper version the desktop app probes.

Separate from ``DESKTOP_PROTOCOL_VERSION``, which versions each frame. The app asks this before any frame
is exchanged, so a node that cannot run a helper is detected without starting one."""
MAX_FRAME_BYTES: int = 2 * 1024 * 1024
MAX_SUBSCRIPTIONS: int = 8

JsonObject = dict[str, Any]
"""One decoded JSON object on the wire. ``Any`` is deliberate: a frame's payload holds heterogeneous
JSON values, and each operation validates its own payload DAO before any value is used."""

DesktopOperation = Literal[
    "project_folder_check",
    "project_folder_create",
    "project_folder_delete",
    "project_folder_delete_preview",
    "project_folder_get",
    "project_folder_get_startable",
    "project_folder_list",
    "list_sessions",
    "session_host_shutdown",
    "session_delete",
    "read_session_history",
    "follow_session_history",
    "stop_following",
    "send_prompt",
    "get_prompt_receipt",
    "list_models",
    "get_session_settings",
    "request_session_settings",
    "get_settings_receipt",
    "list_provider_authentications",
    "start_provider_sign_in",
    "submit_authorization_response",
    "cancel_provider_sign_in",
    # Workspace, read side (114.a.4)
    "workspace_stat",
    "workspace_list",
    "workspace_list_files",
    "workspace_read",
    # Read-only node files (11.a.2)
    "node_file_read",
    # Workspace, write side (114.a.5)
    "workspace_write",
    # Workspace entry operations (07.a.1)
    "workspace_create_file",
    "workspace_create_folder",
    "workspace_rename",
    "workspace_delete",
    # Workspace, HEAD text for the diff editor (114.a.6)
    "workspace_head_text",
    # Slash commands for the composer's autocomplete and command menu (114.b.P)
    "list_slash_commands",
    # Workspace, working-tree status for the Changes list and explorer markers (114.b.E)
    "workspace_git_status",
    # Settings tab: saved Slo settings and user skills (114.b.S)
    "slo_settings_read",
    "slo_settings_write",
    "slo_settings_reveal",
    "user_skills_list",
    "user_skill_create",
    "user_skills_stat",
    "user_skills_list_directory",
    "user_skills_list_files",
    "user_skills_read",
    "user_skills_write",
    # SLO.md tabs: the node's global SLO.md and always-follow prompts (114.b.S2)
    "slo_instructions_list",
    "slo_instructions_stat",
    "slo_instructions_read",
    "slo_instructions_write",
    # Language servers: node-wide status (07.a.3)
    "language_servers_status",
]

DesktopErrorCode = Literal[
    "invalid_request",
    "unsupported_version",
    "project_folder_busy",
    "project_folder_kind_unsupported",
    "project_folder_not_found",
    "unknown_operation",
    "frame_too_large",
    "session_not_found",
    "session_is_running",
    "history_unavailable",
    "too_many_subscriptions",
    "internal_error",
    "invalid_prompt",
    "session_unavailable",
    "idempotency_conflict",
    "project_folder_conflict",
    "project_folder_snapshot_changed",
    "project_folder_unavailable",
    "prompt_not_found",
    "model_unavailable",
    "reasoning_unsupported",
    "settings_request_not_found",
    "sign_in_in_progress",
    "sign_in_not_found",
    "sign_in_method_unsupported",
    "authorization_response_already_submitted",
    "credential_store_unavailable",
    # Deletion (sidebar-delete)
    "git_failed",
    # Workspace (114.a.4 §2.3)
    "path_invalid",
    "path_outside_worktree",
    "file_not_found",
    "not_a_file",
    "workspace_unavailable",
    # Read-only node files (11.a.2)
    "file_permission_denied",
    # Workspace writes (114.a.5 §2.3)
    "file_too_large",
    "file_read_only",
    "file_changed",
    "file_exists",
    "rename_unsupported",
    "trash_unavailable",
    # Settings tab (114.b.S)
    "user_skill_exists",
]


class DesktopErrorDAO(BaseModel):
    """Error body of a response or ``follow_failed`` event. Never carries paths, env or tracebacks."""

    model_config = ConfigDict(frozen=True)

    code: DesktopErrorCode = Field(description="Stable error code the desktop branches on.")
    message: str = Field(description="Human-readable reason, safe to show in the UI.")


class DesktopRequestError(Exception):
    """Raised by desktop domain services; the helper router maps it to an error response."""

    def __init__(self, *, code: DesktopErrorCode, message: str) -> None:
        """Name the stable code and a UI-safe message.

        Args:
            code (DesktopErrorCode): Wire error code.
            message (str): Message safe to show to the user.
        """
        super().__init__(message)
        self.error: DesktopErrorDAO = DesktopErrorDAO(code=code, message=message)


class DesktopRequestDAO(BaseModel):
    """One request line from Electron main. ``operation`` is validated by the router, not here,
    so an unknown operation yields ``unknown_operation`` rather than ``invalid_request``."""

    model_config = ConfigDict(frozen=True)

    protocol_version: int = Field(description="Must equal DESKTOP_PROTOCOL_VERSION.")
    request_id: UUID = Field(description="Correlates the response with this request.")
    operation: str = Field(description="One of DesktopOperation.")
    payload: JsonObject = Field(default_factory=dict, description="Operation payload, parsed by the router.")


class DesktopResponseDAO(BaseModel):
    """One response line, written exactly once per request."""

    model_config = ConfigDict(frozen=True)

    protocol_version: int = Field(default=DESKTOP_PROTOCOL_VERSION, description="Wire version.")
    request_id: Optional[UUID] = Field(description="Request this answers; None when it was unreadable.")
    outcome: Literal["ok", "error"] = Field(description="Whether the operation succeeded.")
    payload: Optional[JsonObject] = Field(default=None, description="Result body when outcome is ok.")
    error: Optional[DesktopErrorDAO] = Field(default=None, description="Error body when outcome is error.")


class DesktopEventFrameDAO(BaseModel):
    """One unsolicited event line for a follow subscription."""

    model_config = ConfigDict(frozen=True)

    protocol_version: int = Field(default=DESKTOP_PROTOCOL_VERSION, description="Wire version.")
    subscription_id: UUID = Field(description="Subscription this event belongs to.")
    event: Literal["history_events", "history_reset", "follow_failed", "authentication_update"] = Field(
        description="Event kind."
    )
    payload: JsonObject = Field(description="HistoryFollowUpdateDAO or SignInUpdateDAO body as JSON.")


# ── Operation payloads ────────────────────────────────────────────────────────


class LanguageServersStatusPayloadDAO(BaseModel):
    """The node-wide language-server status operation takes no inputs."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class SessionHostShutdownPayloadDAO(BaseModel):
    """Name the session whose detached host should receive shutdown."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(min_length=1, max_length=64)


class ReadSessionHistoryPayloadDAO(BaseModel):
    """Payload of ``read_session_history``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Canonical UUID of the session; validated by the reader.")
    after_sequence: int = Field(ge=0, description="Return only events with a higher sequence.")


class FollowSessionHistoryPayloadDAO(ReadSessionHistoryPayloadDAO):
    """Payload of ``follow_session_history``: a page read's cursor, plus the revision of that page."""

    revision: Optional[str] = Field(
        default=None,
        description=(
            "Revision of the page the cursor came from. When the log was rewritten after that read, "
            "the first follow tick is a history_reset. None skips that check."
        ),
    )


class FollowStartedDAO(BaseModel):
    """Response payload of ``follow_session_history``."""

    model_config = ConfigDict(frozen=True)

    subscription_id: UUID = Field(description="Id carried by every event of this subscription.")


class StopFollowingPayloadDAO(BaseModel):
    """Payload of ``stop_following``. An unknown id is a no-op."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: UUID = Field(description="Subscription to cancel.")


class SendPromptPayloadDAO(BaseModel):
    """Payload of ``send_prompt`` (113.a.2.2). Text limits are enforced by the sender as invalid_prompt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Recipient session id.")
    client_message_id: UUID = Field(description="Renderer-generated id; becomes the channel row id.")
    text: str = Field(description="Prompt text.")


class GetPromptReceiptPayloadDAO(BaseModel):
    """Payload of ``get_prompt_receipt`` (113.a.2.2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    client_message_id: UUID = Field(description="Id of a prompt this desktop sent.")


class GetSessionSettingsPayloadDAO(BaseModel):
    """Payload of ``get_session_settings`` (113.a.2.5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Session whose settings to read.")


class RequestSessionSettingsPayloadDAO(BaseModel):
    """Payload of ``request_session_settings`` (113.a.2.5). At least one of model_name and reasoning_level is required.

    The both-missing case is reported by the helper as ``invalid_request``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Recipient session id.")
    client_request_id: UUID = Field(description="Renderer-generated id; becomes the channel row id.")
    model_name: Optional[str] = Field(default=None, min_length=1, description="Model to switch to, if any.")
    reasoning_level: Optional[ReasoningLevel] = Field(default=None, description="Level to switch to, if any.")


class GetSettingsReceiptPayloadDAO(BaseModel):
    """Payload of ``get_settings_receipt`` (113.a.2.5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    client_request_id: UUID = Field(description="Id of a settings request this desktop sent.")


# ── Provider authentication (113.a.2.8) ──────────────────────────────────────────


SignInMethod = Literal["browser_authorization", "device_authorization", "api_key"]
"""How one sign-in attempt authenticates: a browser authorization page, a device code, or a pasted API key."""


class StartProviderSignInPayloadDAO(BaseModel):
    """Payload of ``start_provider_sign_in`` (113.a.2.8 §9.2).

    The key is the only secret in this request. ``api_key`` is required for ``api_key`` sign-in
    and must be absent for the OAuth methods. ``repr`` never shows it.

    ``hide_input_in_errors`` is set because pydantic otherwise echoes the rejected input, key
    included, into ``ValidationError`` text, and the helper chains that error as its cause.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    attempt_id: UUID = Field(description="Renderer-generated id of this sign-in attempt.")
    provider: ProviderName = Field(description="Provider to sign in to.")
    method: SignInMethod = Field(description="Sign-in method for this attempt.")
    api_key: Optional[str] = Field(
        default=None,
        max_length=4096,
        repr=False,
        description="API key to save, without surrounding whitespace. Only for the api_key method.",
    )

    @field_validator("api_key")
    @classmethod
    def trim_surrounding_whitespace(cls, api_key: Optional[str]) -> Optional[str]:
        """Drop the spaces and line breaks a paste leaves around the key.

        WHAT: returns the key without leading or trailing whitespace. Whitespace inside the key is kept.
        WHO: pydantic runs it on every construction, before ``check_api_key_matches_method``.
        WHEN: before the key reaches the credentials file or OpenRouter. A key saved with a trailing
            newline is sent in a request header and the provider rejects it.

        Args:
            api_key (Optional[str]): The key as the renderer sent it, or None for an OAuth method.

        Returns:
            Optional[str]: The trimmed key, or None when no key was sent.
        """
        return None if api_key is None else api_key.strip()

    @model_validator(mode="after")
    def check_api_key_matches_method(self) -> Self:
        """Require a non-blank key exactly when the method is ``api_key``.

        WHAT: rejects a payload whose key presence contradicts its method.
        WHO: pydantic runs it on every construction, including ``_payload_of`` in the helper router.
        WHEN: before any sign-in task starts, so a malformed sign-in saves nothing.

        Returns:
            Self: The validated payload.

        Raises:
            ValueError: When the key is missing or blank for ``api_key``, or present for an OAuth method.
                Pydantic reports it as ValidationError. The message names the rule and never the key.
        """
        is_api_key_method: bool = self.method == "api_key"
        if is_api_key_method and not (self.api_key or "").strip():
            raise ValueError("api_key sign-in needs a non-blank api_key.")
        if not is_api_key_method and self.api_key is not None:
            raise ValueError("Only api_key sign-in accepts an api_key.")
        return self


class SubmitAuthorizationResponsePayloadDAO(BaseModel):
    """Payload of ``submit_authorization_response`` (113.a.2.8 §4.4).

    Carries the code, ``code#state``, query string or redirect URL the user pasted. It is a secret,
    so ``repr`` never shows it. The helper checks that a browser attempt is waiting;
    this DAO checks shape only.

    ``hide_input_in_errors`` is set for the same reason as on ``StartProviderSignInPayloadDAO``: an
    oversize response would otherwise be echoed, in part, into the ``ValidationError`` text.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    attempt_id: UUID = Field(description="Id of the browser sign-in attempt this response answers.")
    authorization_response: str = Field(
        min_length=1,
        max_length=8192,
        repr=False,
        description="Pasted code, code#state, query string or redirect URL. A secret.",
    )


class CancelProviderSignInPayloadDAO(BaseModel):
    """Payload of ``cancel_provider_sign_in`` (113.a.2.8 §6).

    Cancelling an unknown or finished attempt is a no-op, not an error.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    attempt_id: UUID = Field(description="Id of the sign-in attempt to cancel.")


class SessionListDAO(BaseModel):
    """Response payload of ``list_sessions``. ``sessions`` holds LocalSessionSummaryDAO JSON bodies."""

    model_config = ConfigDict(frozen=True)

    sessions: list[JsonObject] = Field(description="LocalSessionSummaryDAO.model_dump(mode='json') items.")


# ── Deletion (sidebar-delete) ─────────────────────────────────────────────


class SessionDeletePayloadDAO(BaseModel):
    """Payload of ``session_delete``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Canonical UUID of the session to delete, descendants included.")


class ProjectFolderDeletePreviewPayloadDAO(BaseModel):
    """Payload of ``project_folder_delete_preview``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    folder_id: UUID = Field(description="Folder whose deletion is previewed.")


class ProjectFolderDeletePayloadDAO(BaseModel):
    """Payload of ``project_folder_delete``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    folder_id: UUID = Field(description="Folder to delete.")
    delete_sessions: bool = Field(
        description="True also deletes the histories of the folder's sessions, descendants included."
    )


# ── Workspace, read side (114.a.4 §6.3.4) ─────────────────────────────────────────


class WorkspaceStatPayloadDAO(BaseModel):
    """Payload of ``workspace_stat``: stamps for up to 32 paths of one session's worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Session whose workdir confines the paths.")
    paths: list[str] = Field(
        min_length=1, max_length=STAT_MAX_PATHS, description="Paths as the editor holds them."
    )


class WorkspaceListPayloadDAO(BaseModel):
    """Payload of ``workspace_list``: the entries of one folder."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Session whose workdir confines the folder.")
    directory: str = Field(description="Folder relative to the workdir; '' is the workdir itself.")


class WorkspaceListFilesPayloadDAO(BaseModel):
    """Payload of ``workspace_list_files``: the quick-open index of the whole worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Session whose workdir is indexed.")


class WorkspaceReadPayloadDAO(BaseModel):
    """Payload of ``workspace_read``: one chunk of one file. Main asks again until ``is_last``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Session whose workdir confines the path.")
    path: str = Field(description="Relative to the workdir, or absolute inside it.")
    offset_bytes: int = Field(default=0, ge=0, description="First byte of the chunk.")
    include_binary: bool = Field(
        default=False,
        description="True returns a binary file's bytes like a text file's.",
    )
    max_bytes: int = Field(
        default=READ_CHUNK_MAX_BYTES,
        ge=1,
        le=READ_CHUNK_MAX_BYTES,
        description="Largest chunk to return.",
    )


class NodeFileReadPayloadDAO(BaseModel):
    """Payload of ``node_file_read``: one read-only chunk of an absolute path on the node."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)

    absolute_path: str = Field(
        min_length=1,
        max_length=PATH_MAX_CHARS,
        pattern=r"^/(?:[^/\x00-\x1f\x7f][^\x00-\x1f\x7f]*)?$",
        description="POSIX path on the node with one leading slash and no ASCII controls.",
        repr=False,
    )
    offset_bytes: int = Field(default=0, ge=0, le=OPEN_MAX_BYTES, description="First byte of the chunk.")
    max_bytes: int = Field(
        default=READ_CHUNK_MAX_BYTES,
        ge=1,
        le=READ_CHUNK_MAX_BYTES,
        description="Maximum bytes in this chunk.",
    )


# ── Workspace, HEAD text (114.a.6 §6.3.4) ─────────────────────────────────────────


EntryDisposal = Literal["trash", "permanent"]


class WorkspaceCreateFolderPayloadDAO(BaseModel):
    """The session and path for a new folder."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: str
    path: str


class WorkspaceRenamePayloadDAO(BaseModel):
    """The session and both paths for a no-replace rename."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: str
    path: str
    new_path: str


class WorkspaceDeletePayloadDAO(BaseModel):
    """The entry and the explicitly requested disposal method."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: str
    path: str
    disposal: EntryDisposal


class WorkspaceHeadTextPayloadDAO(BaseModel):
    """Payload of ``workspace_head_text``: the committed (HEAD) version of one file, for the diff editor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Session whose workdir confines the path and runs git.")
    path: str = Field(
        description="Relative to the workdir, or absolute inside it. It may be deleted on disk."
    )


# ── Workspace, working-tree status (114.b.E) ──────────────────────────────────────


class WorkspaceGitStatusPayloadDAO(BaseModel):
    """Payload of ``workspace_git_status``: the branch and changed files of the session's worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Session whose workdir git reads.")
