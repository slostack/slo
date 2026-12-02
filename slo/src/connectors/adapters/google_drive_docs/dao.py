"""Frozen Google Drive/Docs inputs, readable results and authoritative coordinates."""

from __future__ import annotations

import re
from typing import Annotated, Literal, Optional, Union
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from src.connectors.errors import ConnectorScopeError

DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
MIME_TYPE_RE = re.compile(r"^[a-z0-9.+_-]+/[a-z0-9.+_-]+$")
SCOPE_DRIVE_READONLY = "https://www.googleapis.com/auth/drive.readonly"
SCOPE_DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
SCOPE_DRIVE_FULL = "https://www.googleapis.com/auth/drive"
SCOPE_DOCS_READONLY = "https://www.googleapis.com/auth/documents.readonly"
SCOPE_DOCS_FULL = "https://www.googleapis.com/auth/documents"


def _validate_drive_id(value: str) -> str:
    """Reject IDs that cannot occupy a single Google resource path segment."""
    if not DRIVE_ID_RE.fullmatch(value):
        raise ValueError("invalid_drive_id")
    return value


class _FrozenDAO(BaseModel):
    """Strict immutable outer boundary shared by all leaf DAOs."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class GoogleDriveDocsConfigDAO(_FrozenDAO):
    """Non-secret binding preferences; verified subject is set after authentication."""

    google_account_sub: Optional[str] = Field(default=None, description="Verified Google OIDC subject.")
    default_include_shared_drives: bool = Field(default=False, description="Search all drives by default.")
    request_timeout_seconds: float = Field(default=30.0, ge=1, le=120, description="HTTP timeout seconds.")


class GoogleDriveFileSummaryDAO(_FrozenDAO):
    """One normalized Drive metadata row."""

    file_id: str = Field(description="Google file identifier.")
    name: str = Field(description="File display name.")
    mime_type: str = Field(description="Provider MIME type.")
    modified_time: Optional[str] = Field(default=None, description="Provider modification timestamp.")
    size_bytes: Optional[int] = Field(default=None, description="Stored byte size when supplied.")
    web_view_link: Optional[str] = Field(default=None, description="Provider browser URL.")
    trashed: bool = Field(default=False, description="Whether file is trashed.")
    parents: tuple[str, ...] = Field(default=(), description="Parent folder IDs.")


class GoogleDocTabSummaryDAO(_FrozenDAO):
    """One depth-first tab entry."""

    tab_id: str = Field(description="Tab identifier.")
    title: str = Field(description="Tab title.")
    index: int = Field(description="Provider tab index.")
    parent_tab_id: Optional[str] = Field(default=None, description="Parent tab, or root.")


class GoogleDocStructuralBlockDAO(_FrozenDAO):
    """Live UTF-16 anchor, never an offset into the rendered content."""

    block_kind: Literal["paragraph", "table", "section_break", "table_of_contents", "other"] = Field(
        description="Structural kind."
    )
    start_index: int = Field(ge=0, description="Inclusive live UTF-16 index.")
    end_index: int = Field(ge=1, description="Exclusive live UTF-16 index.")
    tab_id: Optional[str] = Field(default=None, description="Owning tab.")
    text_preview: str = Field(max_length=160, description="Human anchor; not an offset space.")


class ExtractedGoogleDocContentDAO(_FrozenDAO):
    """Readable selected-tab content alongside independent live coordinates."""

    tabs: tuple[GoogleDocTabSummaryDAO, ...] = Field(description="Depth-first tab metadata.")
    active_tab_id: Optional[str] = Field(description="Selected tab, or legacy body.")
    active_tab_title: Optional[str] = Field(description="Selected tab title.")
    body_end_index: int = Field(ge=1, description="Final live UTF-16 end index.")
    coordinates_view_mode: Literal["DEFAULT_FOR_CURRENT_ACCESS"] = Field(
        default="DEFAULT_FOR_CURRENT_ACCESS", description="Live provider coordinate view."
    )
    has_pending_suggestions: bool = Field(
        default=False, description="Selected body contains pending suggestions."
    )
    structural_blocks: tuple[GoogleDocStructuralBlockDAO, ...] = Field(
        default=(), description="Bounded live anchors."
    )
    structural_blocks_truncated: bool = Field(default=False, description="Anchor cap omitted blocks.")
    content: str = Field(description="Readable text, not editable coordinates.")
    truncated: bool = Field(description="Character limit truncated text.")
    total_chars: int = Field(ge=0, description="Rendered characters before truncation.")
    omitted_element_types: tuple[str, ...] = Field(default=(), description="Non-text element kinds omitted.")


class GoogleDriveSearchRequestDAO(_FrozenDAO):
    """One bounded Drive search page."""

    name_contains: Optional[str] = Field(
        default=None, min_length=1, max_length=256, description="Name substring."
    )
    full_text_contains: Optional[str] = Field(
        default=None, min_length=1, max_length=256, description="Full-text substring."
    )
    mime_type: Optional[str] = Field(default=None, description="Exact MIME filter.")
    folder_id: Optional[str] = Field(default=None, description="Parent folder filter.")
    include_trashed: bool = Field(default=False, description="Include trashed files.")
    include_shared_drives: Optional[bool] = Field(
        default=None, description="Override binding shared-drive preference."
    )
    page_size: int = Field(default=20, ge=1, le=50, description="Maximum page rows.")
    page_token: Optional[str] = Field(
        default=None, min_length=1, max_length=2048, description="Opaque next page token."
    )
    order_by: Literal["modifiedTime desc", "name", "createdTime desc"] = Field(
        default="modifiedTime desc", description="Allowlisted ordering."
    )

    @field_validator("mime_type")
    @classmethod
    def _validate_mime_type(cls, value: Optional[str]) -> Optional[str]:
        """Reject malformed MIME query literals."""
        if value is not None and not MIME_TYPE_RE.fullmatch(value):
            raise ValueError("invalid_mime_type")
        return value

    @field_validator("folder_id")
    @classmethod
    def _validate_folder_id(cls, value: Optional[str]) -> Optional[str]:
        """Validate optional folder identity."""
        return _validate_drive_id(value) if value is not None else None


class GoogleDriveReadFileRequestDAO(_FrozenDAO):
    """Bound both downloaded bytes and rendered characters."""

    file_id: str = Field(description="File to read.")
    export_format: Literal["text/plain", "text/markdown"] = Field(
        default="text/plain", description="Doc export MIME."
    )
    max_chars: int = Field(default=32000, ge=1, le=100000, description="Output character cap.")
    max_bytes: int = Field(default=262144, ge=1, le=1048576, description="Streamed byte cap.")
    _file_id = field_validator("file_id")(_validate_drive_id)


class GoogleDocsReadRequestDAO(_FrozenDAO):
    """Read one tab with separate raw JSON and rendered-text limits."""

    document_id: str = Field(description="Document to read.")
    tab_id: Optional[str] = Field(
        default=None, min_length=1, max_length=128, description="Tab selection; first by default."
    )
    max_chars: int = Field(default=32000, ge=1, le=100000, description="Rendered character cap.")
    max_response_bytes: int = Field(
        default=5242880, ge=1024, le=10485760, description="Raw streamed JSON byte cap."
    )
    _document_id = field_validator("document_id")(_validate_drive_id)


class GoogleDocsCreateRequestDAO(_FrozenDAO):
    """Create title with optional body and move; folder requires Drive write scope."""

    title: str = Field(min_length=1, max_length=255, description="Nonblank document title.")
    initial_text: Optional[str] = Field(
        default=None, max_length=200000, description="Full initial body text."
    )
    folder_id: Optional[str] = Field(
        default=None, description="Destination folder, requiring Drive write scope."
    )

    @field_validator("folder_id")
    @classmethod
    def _validate_folder_id(cls, value: Optional[str]) -> Optional[str]:
        """Reject unsafe destination folder IDs before preparation."""
        return _validate_drive_id(value) if value is not None else None

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        """Reject blank titles before creation."""
        if not value.strip():
            raise ValueError("blank_title")
        return value.strip()

    def ensure_folder_scope(self, *, granted_scopes: tuple[str, ...]) -> None:
        """Reject folder moves under Docs-only grants before the first remote effect."""
        if self.folder_id is not None and not {SCOPE_DRIVE_FILE, SCOPE_DRIVE_FULL}.intersection(
            granted_scopes
        ):
            raise ConnectorScopeError("folder_move_requires_drive_scope")


class AppendTextOpDAO(_FrozenDAO):
    """Append to the selected tab."""

    op: Literal["append_text"] = Field(description="Operation discriminator.")
    text: str = Field(min_length=1, description="Text to append.")


class InsertTextAtIndexOpDAO(_FrozenDAO):
    """Insert at an authoritative live UTF-16 coordinate."""

    op: Literal["insert_text_at_index"] = Field(description="Operation discriminator.")
    index: int = Field(ge=1, description="Live UTF-16 insertion index.")
    text: str = Field(min_length=1, description="Text to insert.")


class ReplaceAllTextOpDAO(_FrozenDAO):
    """Replace literal text only in an explicitly selected tab scope."""

    op: Literal["replace_all_text"] = Field(description="Operation discriminator.")
    find_text: str = Field(min_length=1, description="Literal search text.")
    replace_text: str = Field(description="Replacement text.")
    match_case: bool = Field(default=True, description="Case-sensitive matching.")


class DeleteContentRangeOpDAO(_FrozenDAO):
    """Delete a nonempty authoritative UTF-16 range."""

    op: Literal["delete_content_range"] = Field(description="Operation discriminator.")
    start_index: int = Field(ge=1, description="Inclusive live UTF-16 start.")
    end_index: int = Field(ge=2, description="Exclusive live UTF-16 end.")

    @model_validator(mode="after")
    def _require_non_empty_range(self) -> DeleteContentRangeOpDAO:
        """Reject empty or reversed ranges."""
        if self.end_index <= self.start_index:
            raise ValueError("empty_delete_range")
        return self


GoogleDocsEditOperationDAO = Annotated[
    Union[AppendTextOpDAO, InsertTextAtIndexOpDAO, ReplaceAllTextOpDAO, DeleteContentRangeOpDAO],
    Field(discriminator="op"),
]


class GoogleDocsEditRequestDAO(_FrozenDAO):
    """Mandatory revision guard and explicit replacement tab scope."""

    document_id: str = Field(description="Document to edit.")
    expected_revision_id: str = Field(min_length=1, description="Revision obtained from a prior read.")
    tab_id: Optional[str] = Field(default=None, min_length=1, max_length=128, description="Selected tab.")
    replace_all_tabs: bool = Field(
        default=False, description="Explicit replacement-only all-tab authorization."
    )
    operations: tuple[GoogleDocsEditOperationDAO, ...] = Field(
        min_length=1, max_length=50, description="Sequential operations using live UTF-16 indices."
    )
    _document_id = field_validator("document_id")(_validate_drive_id)

    @model_validator(mode="after")
    def _enforce_tab_safety(self) -> GoogleDocsEditRequestDAO:
        """Prevent implicit all-tab replacement and mixed all-tab mutations."""
        if self.replace_all_tabs and (
            self.tab_id is not None or not all(isinstance(op, ReplaceAllTextOpDAO) for op in self.operations)
        ):
            raise ValueError("all_tabs_requires_replacement_only_without_tab_id")
        if (
            not self.replace_all_tabs
            and self.tab_id is None
            and any(isinstance(op, ReplaceAllTextOpDAO) for op in self.operations)
        ):
            raise ValueError("replacement_requires_explicit_tab_scope")
        return self


class GoogleDriveSearchResultDAO(_FrozenDAO):
    """One page; an empty page with a token is not terminal."""

    files: tuple[GoogleDriveFileSummaryDAO, ...] = Field(description="Returned file metadata.")
    next_page_token: Optional[str] = Field(default=None, description="Opaque continuation token.")
    incomplete_search: bool = Field(default=False, description="Provider could not search all corpora.")
    access_scope_note: Optional[str] = Field(default=None, description="App-authorized access caveat.")


class GoogleDriveReadFileResultDAO(_FrozenDAO):
    """Bounded decoded text and original metadata."""

    file_id: str = Field(description="Read file identifier.")
    name: str = Field(description="File name.")
    mime_type: str = Field(description="Original MIME type.")
    modified_time: Optional[str] = Field(default=None, description="Modification timestamp.")
    web_view_link: Optional[str] = Field(default=None, description="Provider browser link.")
    content: str = Field(description="Bounded decoded UTF-8 text.")
    content_format: str = Field(description="Downloaded or exported MIME type.")
    bytes_read: int = Field(ge=0, description="Downloaded bytes.")
    truncated: bool = Field(description="Character limit truncated content.")
    total_chars: int = Field(ge=0, description="Decoded characters before truncation.")


class GoogleDocsReadResultDAO(ExtractedGoogleDocContentDAO):
    """Document metadata plus selected-tab readable content and live anchors."""

    document_id: str = Field(description="Read document identifier.")
    title: str = Field(description="Document title.")
    revision_id: Optional[str] = Field(description="Editor revision; absent for viewers.")
    can_edit_revision: bool = Field(description="A usable revision token was returned.")
    bytes_read: int = Field(ge=0, description="Streamed JSON bytes.")


CreateDetailOutcome = Literal[
    "succeeded",
    "partial_missing_revision_for_body",
    "partial_created_body_rejected",
    "uncertain_body_write",
    "partial_folder_move_parents_read_failed",
    "partial_folder_move_rejected",
    "uncertain_folder_move",
]


class GoogleDocsCreateResultDAO(_FrozenDAO):
    """Known recovery handle, even when later operations failed."""

    document_id: str = Field(description="Created document ID.")
    title: str = Field(description="Frozen title.")
    last_known_revision_id: Optional[str] = Field(
        description="Last acknowledged revision, not necessarily current."
    )
    web_view_link: str = Field(description="Document browser URL.")
    detail_outcome: CreateDetailOutcome = Field(description="Precise terminal creation outcome.")
    warnings: tuple[str, ...] = Field(default=(), description="Safe recovery warnings.")


class GoogleDocsCreateExecutionDAO(_FrozenDAO):
    """Creation result and truthful aggregate write outcome."""

    result: GoogleDocsCreateResultDAO = Field(description="Known created document and terminal detail.")
    write_outcome: Literal["succeeded", "partial", "uncertain"] = Field(
        description="Aggregate write outcome."
    )


class GoogleDocsEditResultDAO(_FrozenDAO):
    """Acknowledged revision-guarded batch result."""

    document_id: str = Field(description="Edited document.")
    previous_revision_id: str = Field(description="Required prior revision.")
    new_revision_id: str = Field(description="Acknowledged new revision.")
    target_tab_scope: str = Field(description="Tab ID, first_tab or all_tabs.")
    applied_operation_count: int = Field(ge=1, description="Sequential operation count.")
    occurrences_replaced: int = Field(ge=0, description="Total acknowledged replacements.")
