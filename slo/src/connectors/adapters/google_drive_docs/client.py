"""Single-attempt bounded Drive v3 and Docs v1 HTTP; OAuth has a separate owner."""

from __future__ import annotations

import json
from typing import Optional, cast
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, quote
import httpx
from pydantic import ValidationError
from src.connectors.adapters.google_drive_docs.dao import (
    GoogleDriveSearchRequestDAO,
    GoogleDriveSearchResultDAO,
    GoogleDriveFileSummaryDAO,
    GoogleDriveReadFileRequestDAO,
    GoogleDriveReadFileResultDAO,
    GoogleDocsReadRequestDAO,
    GoogleDocsReadResultDAO,
    SCOPE_DRIVE_FILE,
    SCOPE_DRIVE_READONLY,
    SCOPE_DRIVE_FULL,
    GoogleDocsCreateRequestDAO,
    GoogleDocsCreateExecutionDAO,
    GoogleDocsCreateResultDAO,
    GoogleDocsEditResultDAO,
    CreateDetailOutcome,
    DRIVE_ID_RE,
)
from src.connectors.dao import WirePlanStepDAO, canonical_json_bytes
from src.connectors.redactor import SecretRedactor
from src.connectors.adapters.google_drive_docs.errors import GoogleDocsRevisionConflictError
from src.connectors.adapters.google_drive_docs.document_parser import GoogleDocsContentExtractor
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorTransportError,
    ConnectorScopeError,
    ConnectorReauthRequiredError,
    ConnectorReauthRequiredAfterPartialWriteError,
    ConnectorUncertainWriteError,
)

_SCOPE_NOTE = "Connected with drive.file scope; results are limited to app-authorized files (no terminal Google Picker is available to authorize additional existing files)."
_SEARCH_FIELDS = (
    "nextPageToken,incompleteSearch,files(id,name,mimeType,modifiedTime,size,webViewLink,trashed,parents)"
)


class GoogleDriveDocsAPIClient:
    """Own bounded HTTP transport; never retry a possible write or close borrowed pools."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 30.0,
        drive_base_url: str = "https://www.googleapis.com/drive/v3",
        docs_base_url: str = "https://docs.googleapis.com/v1",
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        """Validate trusted endpoints without opening a socket; allocate owned pools lazily."""
        self._drive_base_url: str = self._normalize_base_url(value=drive_base_url)
        self._docs_base_url: str = self._normalize_base_url(value=docs_base_url)
        self._timeout_seconds: float = timeout_seconds
        self._http_client: Optional[httpx.AsyncClient] = http_client
        self._owns_http_client: bool = http_client is None
        self._closed: bool = False

    @staticmethod
    def _normalize_base_url(*, value: str) -> str:
        """Allow HTTPS or explicit loopback HTTP only, without credentials/query/fragment."""
        parsed = urlsplit(value)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
            raise ConnectorConfigError("invalid_google_base_url")
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")
        ):
            raise ConnectorConfigError("invalid_google_base_url")
        return value.rstrip("/")

    @property
    def drive_base_url(self) -> str:
        """Return the trusted normalized Drive endpoint frozen into prepared plans."""
        return self._drive_base_url

    @property
    def docs_base_url(self) -> str:
        """Return the trusted normalized Docs endpoint frozen into prepared plans."""
        return self._docs_base_url

    def _get_http_client(self) -> httpx.AsyncClient:
        """Allocate one owned pool on first use, refusing use after close."""
        if self._closed:
            raise ConnectorConfigError("google_client_closed")
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self._timeout_seconds)
        return self._http_client

    async def close(self) -> None:
        """Close only an owned pool, idempotently; borrowed pools remain usable."""
        self._closed = True
        if self._owns_http_client and self._http_client is not None:
            await self._http_client.aclose()

    async def _read_bytes(
        self,
        *,
        access_token: str,
        url: str,
        method: str = "GET",
        params: Optional[dict[str, str]] = None,
        body_json: Optional[str] = None,
        max_bytes: int = 1048576,
        oversized_code: str = "google_response_too_large",
        granted_scopes: tuple[str, ...] = (),
    ) -> bytes:
        """Stream a single attempt with bounded buffers and no redirected credential forwarding."""
        try:
            async with self._get_http_client().stream(
                method=method,
                url=url,
                params=params,
                content=body_json,
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as response:
                buffer = bytearray()
                limit: int = max_bytes if response.is_success else 65536
                # Do not coalesce chunks: a small caller cap must abort before
                # waiting for the provider to finish a larger transport buffer.
                async for chunk in response.aiter_bytes():
                    if len(buffer) + len(chunk) > limit:
                        if not response.is_success:
                            self._raise_http_error(
                                status=response.status_code,
                                body=bytes(buffer),
                                method=method,
                                url=url,
                                granted_scopes=granted_scopes,
                                retry_after=response.headers.get("Retry-After"),
                            )
                        if method != "GET":
                            raise ConnectorUncertainWriteError("malformed_write_response")
                        raise ConnectorConfigError(oversized_code)
                    buffer.extend(chunk)
                self._raise_http_error(
                    status=response.status_code,
                    body=bytes(buffer),
                    method=method,
                    url=url,
                    granted_scopes=granted_scopes,
                    retry_after=response.headers.get("Retry-After"),
                )
                return bytes(buffer)
        except httpx.RequestError:
            if method != "GET":
                raise ConnectorUncertainWriteError("uncertain_write") from None
            raise ConnectorTransportError("google_api_unavailable") from None

    @staticmethod
    def _raise_http_error(
        *,
        status: int,
        body: bytes,
        method: str,
        url: str,
        granted_scopes: tuple[str, ...] = (),
        retry_after: Optional[str] = None,
    ) -> None:
        """Classify provider failures without reflecting secret-bearing response text."""
        if 200 <= status < 300:
            return
        text: str = body.decode(errors="replace")
        if status == 401:
            raise ConnectorReauthRequiredError("google_unauthenticated")
        if status == 403 and "exportSizeLimitExceeded" in text:
            raise ConnectorConfigError("export_size_limit_exceeded")
        if status == 403:
            raise ConnectorScopeError("google_scope_or_access_denied")
        if url.endswith(":batchUpdate") and (
            status in (409, 412)
            or (
                status == 400
                and any(
                    marker in text.lower()
                    for marker in ("failed_precondition", "requiredrevisionid", "revision")
                )
            )
        ):
            raise GoogleDocsRevisionConflictError(
                document_id=url.rsplit("/", 1)[-1].split(":")[0], expected_revision_id=""
            )
        if status == 400:
            raise ConnectorConfigError(
                "invalid_page_token"
                if "pageToken" in text or "invalidValue" in text
                else "invalid_docs_request"
            )
        if status == 404:
            error = ConnectorTransportError("file_not_found")
            if SCOPE_DRIVE_FILE in granted_scopes and not {
                SCOPE_DRIVE_READONLY,
                SCOPE_DRIVE_FULL,
            }.intersection(granted_scopes):
                error.args = ("file_not_found: " + _SCOPE_NOTE,)
            raise error
        if method != "GET" and (status >= 500 or status < 400):
            raise ConnectorUncertainWriteError("uncertain_write")
        error = ConnectorTransportError("google_api_unavailable")
        if method == "GET" and retry_after is not None:
            redactor = SecretRedactor.active()
            setattr(error, "retry_after", redactor.redact_text(text=retry_after) if redactor else retry_after)
        raise error

    @staticmethod
    def _decode_json(*, content: bytes, mutating: bool = False) -> dict[str, object]:
        """Require an object acknowledgement and keep malformed writes uncertain."""
        try:
            decoded: object = json.loads(content)
            if isinstance(decoded, dict):
                return decoded
        except (ValueError, UnicodeError):
            pass
        if mutating:
            raise ConnectorUncertainWriteError("malformed_write_response")
        raise ConnectorTransportError("malformed_google_response")

    @staticmethod
    def _escape_query_literal(*, value: str) -> str:
        """Escape backslashes before quotes for Drive's query grammar."""
        return value.replace("\\", "\\\\").replace("'", "\\'")

    async def search_files(
        self,
        *,
        access_token: str,
        request: GoogleDriveSearchRequestDAO,
        include_shared_drives: bool,
        granted_scopes: tuple[str, ...],
    ) -> GoogleDriveSearchResultDAO:
        """Fetch exactly one page with escaped filters and explicit corpus selection.

        Args:
            access_token: Admitted Google credential.
            request: Validated filters, ordering and opaque page continuation.
            include_shared_drives: Effective binding/request corpus preference.
            granted_scopes: Actual grants used to describe app-authorized-only access.
        Returns:
            Opaque continuation token, including on empty pages, and app-file caveat.
        Raises:
            ConnectorError: Provider rejection, malformed response or network failure.
        """
        clauses: list[str] = [] if request.include_trashed else ["trashed = false"]
        for field, value, operator in (
            ("name", request.name_contains, "contains"),
            ("fullText", request.full_text_contains, "contains"),
            ("mimeType", request.mime_type, "="),
        ):
            if value is not None:
                clauses.append(f"{field} {operator} '{self._escape_query_literal(value=value)}'")
        if request.folder_id is not None:
            clauses.append(f"'{request.folder_id}' in parents")
        params: dict[str, str] = {
            "q": " and ".join(clauses),
            "pageSize": str(request.page_size),
            "orderBy": request.order_by,
            "fields": _SEARCH_FIELDS,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": str(include_shared_drives).lower(),
            "corpora": "allDrives" if include_shared_drives else "user",
        }
        if request.page_token is not None:
            params["pageToken"] = request.page_token
        payload = self._decode_json(
            content=await self._read_bytes(
                access_token=access_token,
                url=f"{self.drive_base_url}/files",
                params=params,
                granted_scopes=granted_scopes,
            )
        )
        files = payload.get("files", [])
        if not isinstance(files, list):
            raise ConnectorTransportError("malformed_google_response")
        return GoogleDriveSearchResultDAO(
            files=tuple(self._file_summary(value=value) for value in files),
            next_page_token=cast(Optional[str], payload.get("nextPageToken")),
            incomplete_search=bool(payload.get("incompleteSearch", False)),
            access_scope_note=(
                _SCOPE_NOTE
                if SCOPE_DRIVE_FILE in granted_scopes
                and not {SCOPE_DRIVE_READONLY, SCOPE_DRIVE_FULL}.intersection(granted_scopes)
                else None
            ),
        )

    @staticmethod
    def _file_summary(*, value: object) -> GoogleDriveFileSummaryDAO:
        """Normalize provider metadata at the external boundary."""
        if not isinstance(value, dict):
            raise ConnectorTransportError("malformed_google_response")
        try:
            return GoogleDriveFileSummaryDAO(
                file_id=value["id"],
                name=value["name"],
                mime_type=value["mimeType"],
                modified_time=value.get("modifiedTime"),
                size_bytes=value.get("size"),
                web_view_link=value.get("webViewLink"),
                trashed=value.get("trashed", False),
                parents=value.get("parents", ()),
            )
        except (KeyError, ValidationError):
            raise ConnectorTransportError("malformed_google_response") from None

    async def read_file(
        self, *, access_token: str, request: GoogleDriveReadFileRequestDAO, granted_scopes: tuple[str, ...]
    ) -> GoogleDriveReadFileResultDAO:
        """Read supported text/export formats with byte enforcement during streaming.

        Args:
            access_token: Admitted credential, used only in the authorization header.
            request: File ID, export format and independent byte/character limits.
            granted_scopes: Current provider grants; not a substitute for service admission.
        Returns:
            Decoded text with exact byte/character counts and truncation metadata.
        Raises:
            ConnectorConfigError: Unsupported MIME type or exceeded byte/export limit.
            ConnectorReauthRequiredError: Google rejected the credential.
            ConnectorScopeError: Google denied access.
            ConnectorTransportError: Metadata or transport could not be read.
            asyncio.CancelledError: Cancellation closes the active stream and propagates.
        """
        url: str = f"{self.drive_base_url}/files/{request.file_id}"
        metadata = self._file_summary(
            value=self._decode_json(
                content=await self._read_bytes(
                    access_token=access_token,
                    url=url,
                    granted_scopes=granted_scopes,
                    params={
                        "fields": "id,name,mimeType,modifiedTime,size,webViewLink,trashed",
                        "supportsAllDrives": "true",
                    },
                )
            )
        )
        exports: dict[str, str] = {
            "application/vnd.google-apps.document": request.export_format,
            "application/vnd.google-apps.spreadsheet": "text/csv",
            "application/vnd.google-apps.presentation": "text/plain",
        }
        content_format: str = exports.get(metadata.mime_type, metadata.mime_type)
        params: dict[str, str]
        if metadata.mime_type in exports:
            url += "/export"
            params = {"mimeType": content_format}
        else:
            self._ensure_text_file(metadata=metadata, max_bytes=request.max_bytes)
            params = {"alt": "media", "supportsAllDrives": "true"}
        content: bytes = await self._read_bytes(
            access_token=access_token,
            url=url,
            params=params,
            max_bytes=request.max_bytes,
            oversized_code="file_too_large",
            granted_scopes=granted_scopes,
        )
        text: str = content.decode("utf-8", errors="replace")
        return GoogleDriveReadFileResultDAO(
            file_id=metadata.file_id,
            name=metadata.name,
            mime_type=metadata.mime_type,
            modified_time=metadata.modified_time,
            web_view_link=metadata.web_view_link,
            content=text[: request.max_chars],
            content_format=content_format,
            bytes_read=len(content),
            truncated=len(text) > request.max_chars,
            total_chars=len(text),
        )

    @staticmethod
    def _ensure_text_file(*, metadata: GoogleDriveFileSummaryDAO, max_bytes: int) -> None:
        """Reject binary downloads and known oversized text before dispatch."""
        if not metadata.mime_type.startswith("text/") and metadata.mime_type not in (
            "application/json",
            "application/xml",
            "application/yaml",
            "application/x-yaml",
            "application/markdown",
        ):
            raise ConnectorConfigError("unsupported_mime_type")
        if metadata.size_bytes is not None and metadata.size_bytes > max_bytes:
            raise ConnectorConfigError("file_too_large")

    async def read_document(
        self, *, access_token: str, request: GoogleDocsReadRequestDAO, granted_scopes: tuple[str, ...]
    ) -> GoogleDocsReadResultDAO:
        """Stream bounded Docs JSON; viewer reads never invent an edit revision.

        Args:
            access_token: Admitted Google credential.
            request: Document/tab selection and independent JSON/text bounds.
            granted_scopes: Current provider grants; authorization remains service-owned.
        Returns:
            Selected tab text and authoritative live UTF-16 anchors, not rendered offsets.
        Raises:
            ConnectorConfigError: Unknown tab, malformed structure or oversized JSON.
            ConnectorReauthRequiredError: Google rejected the credential.
            ConnectorScopeError: Google denied access.
            ConnectorTransportError: JSON or transport could not be read.
            asyncio.CancelledError: Cancellation closes the active stream and propagates.
        """
        content: bytes = await self._read_bytes(
            access_token=access_token,
            url=f"{self.docs_base_url}/documents/{request.document_id}",
            params={"includeTabsContent": "true", "suggestionsViewMode": "DEFAULT_FOR_CURRENT_ACCESS"},
            max_bytes=request.max_response_bytes,
            oversized_code="document_json_too_large",
            granted_scopes=granted_scopes,
        )
        payload = self._decode_json(content=content)
        extracted = GoogleDocsContentExtractor.extract(
            document_json=payload,
            tab_id=request.tab_id,
            max_chars=request.max_chars,
            max_structural_blocks=200,
        )
        revision = payload.get("revisionId") or None
        return GoogleDocsReadResultDAO(
            **extracted.model_dump(),
            document_id=request.document_id,
            title=cast(str, payload.get("title", "")),
            revision_id=cast(Optional[str], revision),
            can_edit_revision=revision is not None,
            bytes_read=len(content),
        )

    @staticmethod
    def _revision(*, value: object) -> Optional[str]:
        """Accept bounded opaque revisions without control characters."""
        if value is None:
            return None
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ConnectorUncertainWriteError("malformed_write_response")
        return value

    async def execute_create_plan(
        self,
        *,
        access_token: str,
        request: GoogleDocsCreateRequestDAO,
        wire_plan_steps: tuple[WirePlanStepDAO, ...],
        reconciliation_ids: dict[str, str],
    ) -> GoogleDocsCreateExecutionDAO:
        """Execute a frozen create sequence once; publish IDs before any later await.

        Args:
            access_token: Admitted Google credential.
            request: Validated frozen arguments for result metadata only.
            wire_plan_steps: Ordered prepared HTTP operations.
            reconciliation_ids: Caller-owned recovery accumulator, retained on error/cancel.
        Returns:
            Truthful success, partial or uncertain result with the created document handle.
        Raises:
            ConnectorReauthRequiredError: Any step receives 401, with IDs already accumulated.
            ConnectorUncertainWriteError: Creation itself lacks a trustworthy acknowledgement.
            asyncio.CancelledError: Cancellation propagates immediately without replay.
        """
        if not wire_plan_steps or wire_plan_steps[0].step_id != "create_document":
            raise ConnectorConfigError("invalid_create_plan")
        first = wire_plan_steps[0]
        payload = self._decode_json(
            content=await self._read_bytes(
                access_token=access_token,
                method=first.method,
                url=first.target_template,
                body_json=first.body_json,
            ),
            mutating=True,
        )
        document_id = payload.get("documentId")
        if not isinstance(document_id, str) or not DRIVE_ID_RE.fullmatch(document_id):
            raise ConnectorUncertainWriteError("malformed_create_response")
        reconciliation_ids["document_id"] = document_id
        revision: Optional[str] = self._revision(value=payload.get("revisionId"))
        if revision is not None:
            reconciliation_ids["last_known_revision_id"] = revision
        parents: tuple[str, ...] = ()
        for step in wire_plan_steps[1:]:
            if step.step_id == "insert_initial_text" and revision is None:
                return self._create_outcome(
                    request=request,
                    reconciliation_ids=reconciliation_ids,
                    detail="partial_missing_revision_for_body",
                )
            try:
                url = self._bind_document_segment(template=step.target_template, document_id=document_id)
                body_json: str = step.body_json
                if step.step_id == "insert_initial_text":
                    body = json.loads(body_json)
                    if body["writeControl"]["requiredRevisionId"] != "{post_create_revision_id}":
                        raise ConnectorConfigError("invalid_create_plan")
                    body["writeControl"]["requiredRevisionId"] = revision
                    body_json = canonical_json_bytes(value=body).decode()
                if step.step_id == "move_to_folder":
                    move_url = self._move_url(url=url, parents=parents)
                    if move_url is None:
                        continue
                    url = move_url
                payload = self._decode_json(
                    content=await self._read_bytes(
                        access_token=access_token,
                        method=step.method,
                        url=url,
                        body_json=body_json if step.method != "GET" else None,
                    ),
                    mutating=step.method != "GET",
                )
                if step.step_id == "insert_initial_text":
                    control = payload.get("writeControl")
                    revision = self._revision(
                        value=control.get("requiredRevisionId") if isinstance(control, dict) else None
                    )
                    if revision is None:
                        raise ConnectorUncertainWriteError("malformed_write_response")
                    reconciliation_ids["last_known_revision_id"] = revision
                elif step.step_id == "fetch_initial_parents":
                    parents = self._parents(value=payload.get("parents", []))
                elif step.step_id == "move_to_folder" and payload.get("id") != document_id:
                    raise ConnectorUncertainWriteError("malformed_write_response")
            except ConnectorReauthRequiredError as error:
                raise ConnectorReauthRequiredAfterPartialWriteError(
                    error.error_code or "google_unauthenticated",
                    reconciliation_ids=reconciliation_ids,
                    verification_hint="Document created; reconnect and inspect it instead of creating another.",
                ) from error
            except (ConnectorConfigError, ConnectorScopeError, ConnectorTransportError) as error:
                uncertain: bool = isinstance(error, ConnectorUncertainWriteError)
                detail: CreateDetailOutcome
                if step.step_id == "fetch_initial_parents":
                    detail = "partial_folder_move_parents_read_failed"
                elif step.step_id == "insert_initial_text":
                    detail = "uncertain_body_write" if uncertain else "partial_created_body_rejected"
                else:
                    detail = "uncertain_folder_move" if uncertain else "partial_folder_move_rejected"
                return self._create_outcome(
                    request=request, reconciliation_ids=reconciliation_ids, detail=detail
                )
        return self._create_outcome(
            request=request, reconciliation_ids=reconciliation_ids, detail="succeeded"
        )

    @staticmethod
    def _bind_document_segment(*, template: str, document_id: str) -> str:
        """Substitute only the dedicated URI path segment, never arbitrary strings or JSON."""
        parsed = urlsplit(template)
        segments = parsed.path.split("/")
        for index, segment in enumerate(segments):
            if segment == "{created_document_id}":
                segments[index] = quote(document_id, safe="")
            elif segment == "{created_document_id}:batchUpdate":
                segments[index] = quote(document_id, safe="") + ":batchUpdate"
        return urlunsplit((parsed.scheme, parsed.netloc, "/".join(segments), parsed.query, parsed.fragment))

    @staticmethod
    def _parents(*, value: object) -> tuple[str, ...]:
        """Reject hostile parent IDs before constructing any move request."""
        if not isinstance(value, list) or any(
            not isinstance(parent, str) or not DRIVE_ID_RE.fullmatch(parent) for parent in value
        ):
            raise ConnectorTransportError("invalid_initial_parents")
        return tuple(value)

    @staticmethod
    def _move_url(*, url: str, parents: tuple[str, ...]) -> Optional[str]:
        """Remove old parents structurally, skipping an already-correct single parent."""
        parsed = urlsplit(url)
        query = dict(parse_qsl(parsed.query))
        destination = query["addParents"]
        if parents == (destination,):
            return None
        removals = tuple(parent for parent in parents if parent != destination)
        if removals:
            query["removeParents"] = ",".join(removals)
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))

    @staticmethod
    def _create_outcome(
        *,
        request: GoogleDocsCreateRequestDAO,
        reconciliation_ids: dict[str, str],
        detail: CreateDetailOutcome,
    ) -> GoogleDocsCreateExecutionDAO:
        """Never erase a known handle or present partial/uncertain creation as success."""
        document_id: str = reconciliation_ids["document_id"]
        return GoogleDocsCreateExecutionDAO(
            result=GoogleDocsCreateResultDAO(
                document_id=document_id,
                title=request.title,
                last_known_revision_id=reconciliation_ids.get("last_known_revision_id"),
                web_view_link=f"https://docs.google.com/document/d/{document_id}/edit",
                detail_outcome=detail,
            ),
            write_outcome=(
                "succeeded"
                if detail == "succeeded"
                else ("uncertain" if detail.startswith("uncertain") else "partial")
            ),
        )

    async def execute_edit_batch(
        self,
        *,
        access_token: str,
        document_id: str,
        expected_revision_id: str,
        tab_id: Optional[str],
        replace_all_tabs: bool,
        operation_count: int,
        wire_plan_json: str,
        reconciliation_ids: dict[str, str],
    ) -> GoogleDocsEditResultDAO:
        """Transmit a guarded frozen batch once; keep the last known revision on uncertainty.

        Args:
            access_token: Admitted Google credential.
            document_id: Validated document identifier from frozen arguments.
            expected_revision_id: Revision observed by the preceding document read.
            tab_id: Explicit tab, or None for first-tab/all-tab semantics.
            replace_all_tabs: Whether this is an explicitly approved replacement-only batch.
            operation_count: Number of sequential operations in the frozen batch.
            wire_plan_json: Validated frozen request bytes, transmitted unchanged.
            reconciliation_ids: Caller-owned accumulator updated before dispatch and on acknowledgement.
        Returns:
            Acknowledged revision, target tab scope and replacement count.
        Raises:
            GoogleDocsRevisionConflictError: Re-read before proposing another edit.
            ConnectorUncertainWriteError: The write may have happened; never retry automatically.
            ConnectorReauthRequiredError: Google rejected the credential.
            ConnectorConfigError: Google rejected the requested edit.
            ConnectorScopeError: Google denied access.
            ConnectorTransportError: Other provider rejection.
            asyncio.CancelledError: Propagates with the accumulator retained by the caller.
        """
        reconciliation_ids.update(document_id=document_id, last_known_revision_id=expected_revision_id)
        try:
            content = await self._read_bytes(
                access_token=access_token,
                method="POST",
                url=f"{self.docs_base_url}/documents/{document_id}:batchUpdate",
                body_json=wire_plan_json,
            )
        except GoogleDocsRevisionConflictError:
            raise GoogleDocsRevisionConflictError(
                document_id=document_id, expected_revision_id=expected_revision_id
            ) from None
        payload = self._decode_json(content=content, mutating=True)
        control = payload.get("writeControl")
        revision = self._revision(
            value=control.get("requiredRevisionId") if isinstance(control, dict) else None
        )
        if revision is None:
            raise ConnectorUncertainWriteError("malformed_write_response")
        reconciliation_ids["last_known_revision_id"] = revision
        replacements: int = 0
        replies = payload.get("replies", [])
        if not isinstance(replies, list):
            raise ConnectorUncertainWriteError("malformed_write_response")
        for reply in replies:
            if not isinstance(reply, dict):
                raise ConnectorUncertainWriteError("malformed_write_response")
            replacement = reply.get("replaceAllText", {})
            count = replacement.get("occurrencesChanged", 0) if isinstance(replacement, dict) else None
            if type(count) is not int or count < 0:
                raise ConnectorUncertainWriteError("malformed_write_response")
            replacements += count
        return GoogleDocsEditResultDAO(
            document_id=document_id,
            previous_revision_id=expected_revision_id,
            new_revision_id=revision,
            target_tab_scope="all_tabs" if replace_all_tabs else (tab_id or "first_tab"),
            applied_operation_count=operation_count,
            occurrences_replaced=replacements,
        )
