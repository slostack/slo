"""Result shapes of the workspace operations (114.a.4 §6.3.3, §6.3.4). snake_case on the wire."""

from __future__ import annotations

from typing import Literal, Optional, Self

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from src.desktop.protocol import DesktopErrorDAO, EntryDisposal
from src.desktop.workspace.limits import EDIT_MAX_BYTES
from src.desktop.workspace.worktree_entry import RenameOutcome

__all__ = [
    "FileStampDAO",
    "FileVersionDAO",
    "LineEnding",
    "ReadOnlyReason",
    "WorkspaceEntryDAO",
    "HeadTextReason",
    "WorkingTreeChange",
    "WorkspaceChangedFileDAO",
    "WorkspaceFileIndexDAO",
    "WorkspaceGitStatusResultDAO",
    "WorkspaceHeadTextResultDAO",
    "WorkspaceListResultDAO",
    "WorkspaceReadResultDAO",
    "WorkspaceStatItemDAO",
    "WorkspaceStatResultDAO",
    "WorkspaceCreateFilePayloadDAO",
    "WorkspaceDeleteResultDAO",
    "WorkspaceEntryPathResultDAO",
    "WorkspaceRenameResultDAO",
    "WorkspaceWritePayloadDAO",
    "WorkspaceWriteResultDAO",
    "WritePrecondition",
]

ReadOnlyReason = Literal["binary", "not_utf8", "over_edit_limit", "truncated_at_open_limit"]
"""Why the editor shows a file read-only. ``not_utf8`` is set by main, which sees the whole text."""

LineEnding = Literal["lf", "crlf", "mixed", "none"]
"""Line-break style found in the first 64 KiB of a file."""


class FileStampDAO(BaseModel):
    """What ``stat`` says about a file: cheap, but can stay equal across a same-size edit."""

    model_config = ConfigDict(frozen=True)

    mtime_ns: int = Field(ge=0, description="Modification time in nanoseconds since the epoch.")
    size_bytes: int = Field(ge=0, description="File size in bytes.")

    @field_serializer("mtime_ns", when_used="json")
    def write_mtime_ns_as_decimal_text(self, mtime_ns: int) -> str:
        """Write the nanosecond time as decimal text on the wire.

        WHAT: ``model_dump(mode="json")`` emits ``"1764840000123456789"`` instead of a number.
        WHO: Pydantic, for every JSON dump of a stamp or version.
        WHEN: On every response frame. Electron main parses frames with ``JSON.parse``, which turns any
            integer above 2^53 into a rounded double; nanoseconds since the epoch are about 1.7e18.

        Args:
            mtime_ns (int): Modification time in nanoseconds.

        Returns:
            str: The same value as decimal text.
        """
        return str(mtime_ns)


class FileVersionDAO(FileStampDAO):
    """Identifies the bytes of a file as read: its stamp plus a hash of its content."""

    sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="Hash of the bytes read (up to the open limit)."
    )


class WorkspaceEntryDAO(BaseModel):
    """One file or folder of a worktree, as the explorer shows it."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="Last path component.")
    path: str = Field(description="Posix path relative to the root.")
    kind: Literal["file", "directory"] = Field(description="Kind after following a symlink.")
    size_bytes: Optional[int] = Field(default=None, description="Files only; None for folders.")
    is_symlink: bool = Field(description="Whether the entry itself is a symlink.")


class WorkspaceStatItemDAO(BaseModel):
    """The answer for one path of a stat batch. One failed path does not fail the batch."""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="The path as it was asked for.")
    outcome: Literal["ok", "error"] = Field(description="Whether this path could be stat'ed.")
    entry: Optional[WorkspaceEntryDAO] = Field(default=None, description="Set when outcome is ok.")
    stamp: Optional[FileStampDAO] = Field(default=None, description="Set when outcome is ok.")
    error: Optional[DesktopErrorDAO] = Field(default=None, description="Set when outcome is error.")


class WorkspaceStatResultDAO(BaseModel):
    """Response payload of ``workspace_stat``: one item per asked path, in order."""

    model_config = ConfigDict(frozen=True)

    items: list[WorkspaceStatItemDAO] = Field(description="One item per path.")


class WorkspaceListResultDAO(BaseModel):
    """Response payload of ``workspace_list``: one folder, folders first, then names without case."""

    model_config = ConfigDict(frozen=True)

    directory: str = Field(description="The folder, relative to the root; '' for the root.")
    entries: list[WorkspaceEntryDAO] = Field(description="Entries, without .git and gitignored ones.")
    truncated: bool = Field(description="True when the entry limit or the walk deadline stopped the scan.")


class WorkspaceFileIndexDAO(BaseModel):
    """Response payload of ``workspace_list_files``: the quick-open index."""

    model_config = ConfigDict(frozen=True)

    paths: list[str] = Field(description="Sorted posix paths of files, relative to the root.")
    truncated: bool = Field(description="True when a count, size or time limit stopped the walk.")


class WorkspaceReadResultDAO(BaseModel):
    """Response payload of ``workspace_read``: one chunk of one file and the file's version."""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="POSIX path relative to the root; canonical absolute for node_file_read.")
    version: FileVersionDAO = Field(description="Version of the file at this request; equal across chunks.")
    total_bytes: int = Field(ge=0, description="Size of the whole file, which may exceed what is sent.")
    offset_bytes: int = Field(ge=0, description="First byte of this chunk.")
    chunk_base64: str = Field(description="The chunk's bytes, base64; '' for a binary file.")
    is_last: bool = Field(description="True when no further chunk follows.")
    is_binary: bool = Field(description="True when a NUL appears in the first 8 KiB.")
    read_only_reason: Optional[ReadOnlyReason] = Field(
        description="Why the file opens read-only, if it does."
    )
    line_ending: LineEnding = Field(description="Line-break style of the first 64 KiB.")


# ── Write side (114.a.5) ──────────────────────────────────────────────────────

WritePrecondition = Literal["version_matches", "must_not_exist"]
"""What a write requires of the file it replaces. There is no blind overwrite (D13)."""


class WorkspaceWritePayloadDAO(BaseModel):
    """Payload of ``workspace_write``: the whole new text of one file and the version it replaces.

    It lives here, not in ``protocol.py`` with the read payloads, because it carries a ``FileVersionDAO`` and
    this module already imports ``protocol``; the reverse import would be a cycle.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(description="Session whose workdir confines the path.")
    path: str = Field(description="Relative to the workdir, or absolute inside it.")
    content_base64: str = Field(
        description="The whole file, UTF-8 bytes in base64; at most EDIT_MAX_BYTES decoded."
    )
    precondition: WritePrecondition = Field(
        description="version_matches: the file's bytes hash to expected_version.sha256. must_not_exist: no file there."
    )
    expected_version: Optional[FileVersionDAO] = Field(
        default=None, description="The version the write replaces; required by version_matches."
    )

    @model_validator(mode="after")
    def require_the_replaced_version(self) -> Self:
        """Refuse ``version_matches`` without the version it names.

        WHAT: A write that would replace a file must say which bytes it replaces.
        WHO: Pydantic, while ``_payload_of`` validates the request.
        WHEN: On every ``workspace_write``; the helper turns the error into ``invalid_request``.

        Returns:
            Self: The payload, unchanged.

        Raises:
            ValueError: ``version_matches`` without ``expected_version``.
        """
        if self.precondition == "version_matches" and self.expected_version is None:
            raise ValueError("version_matches needs expected_version.")
        return self


class WorkspaceCreateFilePayloadDAO(BaseModel):
    """A create-only request carrying the new file's UTF-8 text."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: str
    path: str
    content: str = Field(max_length=EDIT_MAX_BYTES)
    encoding: Literal["utf-8"]


class WorkspaceEntryPathResultDAO(BaseModel):
    """The normalized worktree path of the affected entry."""

    model_config = ConfigDict(frozen=True)
    path: str


class WorkspaceRenameResultDAO(WorkspaceEntryPathResultDAO):
    """The requested destination and, if restoration failed, the actual recovery path."""

    new_path: str
    outcome: RenameOutcome
    recovery_path: str | None = None

    @model_validator(mode="after")
    def require_recovery_path_only_when_stopped(self) -> Self:
        """Keep the outcome and its recovery path consistent on the wire.

        Returns:
            Self: This result when consistent.

        Raises:
            ValueError: A recovery path is present without ``stopped_halfway``, or absent with it.
        """
        if (self.outcome == "stopped_halfway") != (self.recovery_path is not None):
            raise ValueError("Only a stopped rename has a recovery path.")
        return self


class WorkspaceDeleteResultDAO(WorkspaceEntryPathResultDAO):
    """The path removed and the disposal method that was committed."""

    disposal: EntryDisposal


class WorkspaceWriteResultDAO(BaseModel):
    """Response payload of ``workspace_write``: the file as it is after the write."""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="Normalised posix path relative to the root.")
    version: FileVersionDAO = Field(
        description="Stamp of the written file and the hash of the bytes written."
    )


# ── HEAD text (114.a.6) ───────────────────────────────────────────────────────

HeadTextReason = Literal["not_a_repository", "over_limit"]
"""Why a HEAD version carries no text although the diff editor asked for it."""


class WorkspaceHeadTextResultDAO(BaseModel):
    """Response payload of ``workspace_head_text``: the committed version of one file, or why there is none."""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="Normalised posix path relative to the workdir.")
    exists_in_head: bool = Field(
        description="False for an untracked or new file, an unborn HEAD, or a workdir git does not know."
    )
    content_base64: Optional[str] = Field(
        default=None, description="The HEAD bytes, base64; None when absent, binary or over the limit."
    )
    is_binary: bool = Field(default=False, description="True when a NUL appears in the first 8 KiB.")
    reason: Optional[HeadTextReason] = Field(
        default=None, description="not_a_repository (or git missing), or over_limit (more than 1 MiB)."
    )


# ── Working-tree status (114.b.E) ─────────────────────────────────────────────

WorkingTreeChange = Literal["modified", "added", "deleted", "untracked"]
"""How a file differs from HEAD: ``added`` is staged new, ``untracked`` is new and not staged."""


class WorkspaceChangedFileDAO(BaseModel):
    """One file of the worktree that differs from HEAD."""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="Posix path relative to the workdir.")
    change: WorkingTreeChange = Field(description="How the file differs from HEAD.")


class WorkspaceGitStatusResultDAO(BaseModel):
    """Response payload of ``workspace_git_status``: the worktree's branch and its changed files."""

    model_config = ConfigDict(frozen=True)

    is_repository: bool = Field(description="False when git is missing or the workdir is in no repository.")
    branch: Optional[str] = Field(
        default=None, description="Checked-out branch; None when detached or no repository."
    )
    changes: list[WorkspaceChangedFileDAO] = Field(
        default_factory=list, description="Changed files under the workdir, in git's order."
    )
    truncated: bool = Field(
        default=False, description="True when the change or path-size limit cut the list."
    )
