"""Drive/Docs protocol adapter; foundation retains authorization and persistence ownership."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from typing import Optional
from pydantic import BaseModel, ValidationError
from src.connectors.adapters.google_auth import (
    GOOGLE_SCOPE_OPENID,
    GOOGLE_SCOPE_USERINFO_EMAIL,
    GoogleAuthHelper,
)
from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
from src.connectors.adapters.google_drive_docs.dao import (
    GoogleDriveDocsConfigDAO,
    GoogleDriveSearchRequestDAO,
    GoogleDriveReadFileRequestDAO,
    GoogleDocsReadRequestDAO,
    GoogleDocsCreateRequestDAO,
    GoogleDocsEditRequestDAO,
    AppendTextOpDAO,
    InsertTextAtIndexOpDAO,
    ReplaceAllTextOpDAO,
    DeleteContentRangeOpDAO,
    SCOPE_DRIVE_READONLY,
    SCOPE_DRIVE_FILE,
    SCOPE_DRIVE_FULL,
    SCOPE_DOCS_READONLY,
    SCOPE_DOCS_FULL,
)
from src.connectors.dao import (
    ConnectorDescriptorDAO,
    ConnectorAuthMethod,
    ConnectorTransportMode,
    ConnectorActionSpecDAO,
    ConnectorActionClass,
    AdapterAuthRequestDAO,
    AuthResultDAO,
    RefreshResultDAO,
    ConnectorExecutionContextDAO,
    AdapterPreparedActionDAO,
    PreparedActionDAO,
    ConnectorActionResultDAO,
    WirePlanStepDAO,
    ActionConfirmationPreviewDAO,
    ConfirmationPreviewFieldDAO,
    ConfirmationPreviewContentSectionDAO,
    canonical_json_bytes,
)
from src.connectors.errors import ConnectorConfigError, ConnectorError, UnknownConnectorActionError
from src.connectors.protocol import AuthCallbacksProtocol

_INPUTS: dict[str, type[BaseModel]] = {
    "google_drive_search_files": GoogleDriveSearchRequestDAO,
    "google_drive_read_file": GoogleDriveReadFileRequestDAO,
    "google_docs_read_document": GoogleDocsReadRequestDAO,
    "google_docs_create_document": GoogleDocsCreateRequestDAO,
    "google_docs_edit_document": GoogleDocsEditRequestDAO,
}
_READS: frozenset[str] = frozenset(
    ("google_drive_search_files", "google_drive_read_file", "google_docs_read_document")
)
_DEFAULT_SCOPES: tuple[str, ...] = (
    SCOPE_DRIVE_FULL,
    SCOPE_DOCS_FULL,
    GOOGLE_SCOPE_OPENID,
    GOOGLE_SCOPE_USERINFO_EMAIL,
)


def _canonical(*, value: object) -> str:
    """Use foundation canonical JSON for every frozen plan byte."""
    return canonical_json_bytes(value=value).decode("utf-8")


class GoogleDriveDocsConnectorAdapter:
    """Five actions over one shared Google account; no database or tool registration."""

    def __init__(
        self,
        *,
        google_auth_helper: Optional[GoogleAuthHelper] = None,
        api_client: Optional[GoogleDriveDocsAPIClient] = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        """Capture inert collaborators; close only defaults owned by this adapter."""
        self._google_auth: Optional[GoogleAuthHelper] = google_auth_helper
        self._owns_google_auth: bool = google_auth_helper is None
        self._api_client: GoogleDriveDocsAPIClient = api_client or GoogleDriveDocsAPIClient(
            timeout_seconds=timeout_seconds
        )
        self._owns_api_client: bool = api_client is None

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Declare the operator-approved shared-Google defaults: full Drive and Docs plus OIDC identity."""
        return ConnectorDescriptorDAO(
            connector_id="google_drive_docs",
            display_name="Google Drive & Docs",
            provider_key="google",
            supported_auth_methods=(ConnectorAuthMethod.OAUTH_PKCE,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
            default_scopes=_DEFAULT_SCOPES,
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Publish strict schemas and truthful OR-of-AND provider scope alternatives."""
        drive_scopes = (SCOPE_DRIVE_READONLY, SCOPE_DRIVE_FILE, SCOPE_DRIVE_FULL)
        scopes: dict[str, tuple[str, ...]] = {
            "google_drive_search_files": drive_scopes,
            "google_drive_read_file": drive_scopes,
            "google_docs_read_document": (
                SCOPE_DRIVE_READONLY,
                SCOPE_DOCS_READONLY,
                SCOPE_DOCS_FULL,
                SCOPE_DRIVE_FILE,
                SCOPE_DRIVE_FULL,
            ),
            "google_docs_create_document": (SCOPE_DRIVE_FILE, SCOPE_DOCS_FULL, SCOPE_DRIVE_FULL),
            "google_docs_edit_document": (SCOPE_DOCS_FULL, SCOPE_DRIVE_FILE, SCOPE_DRIVE_FULL),
        }
        return tuple(
            ConnectorActionSpecDAO(
                action_id=action_id,
                description=self._action_description(action_id=action_id),
                action_class=(
                    ConnectorActionClass.READ if action_id in _READS else ConnectorActionClass.MUTATING
                ),
                required_scopes=(),
                accepted_scope_sets=tuple((scope,) for scope in scopes[action_id]),
                input_json_schema=model.model_json_schema(),
            )
            for action_id, model in _INPUTS.items()
        )

    @staticmethod
    def _action_description(*, action_id: str) -> str:
        """Describe an action and its coordinate boundary without leaking implementation plans."""
        description: str = action_id.replace("_", " ")
        if action_id not in {"google_docs_read_document", "google_docs_edit_document"}:
            return description
        return (
            description + ". Rendered content is not editable offset space; use authoritative UTF-16 "
            "structural_blocks/body_end_index or prefer replace_all_text/append_text."
        )

    def _get_google_auth(self) -> GoogleAuthHelper:
        """Construct the owned shared Google helper only when authentication is needed."""
        if self._google_auth is None:
            self._google_auth = GoogleAuthHelper()
        return self._google_auth

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Validate preferences before consent and return helper-verified Google identity.

        Args:
            request: Foundation-owned cumulative scopes, expected identity and preferences.
            callbacks: Borrowed CLI/TUI consent presentation and redirect input.
        Returns:
            Credentials and verified subject with non-secret Drive binding preferences.
        Raises:
            ValidationError: Binding preferences are invalid, before consent starts.
            ConnectorError: Shared Google authentication failed; no adapter persistence occurs.
            asyncio.CancelledError: Consent was cancelled; propagated to the lifecycle owner.
        """
        config = GoogleDriveDocsConfigDAO.model_validate(request.config)
        result = await self._get_google_auth().authenticate(
            request=request, callbacks=callbacks, transport_mode=ConnectorTransportMode.NATIVE
        )
        config = config.model_copy(update={"google_account_sub": result.account_subject})
        return result.model_copy(update={"config": config.model_dump()})

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Delegate refresh without publishing credentials or changing stored generations.

        Args:
            context: Coherent connection, binding and credential supplied by foundation.
        Returns:
            Refresh metadata for atomic publication by ConnectorTokenRefresher.
        Raises:
            ConnectorError: Google rejected refresh or its response was malformed.
            asyncio.CancelledError: Propagated without retry.
        """
        return await self._get_google_auth().refresh(context=context)

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Delegate revocation after foundation shared-account authorization.

        Args:
            context: Credential selected by the shared lifecycle owner for revocation.
        Raises:
            ConnectorError: Remote revocation failed; foundation owns local teardown.
            asyncio.CancelledError: Propagated without retry.
        """
        await self._get_google_auth().revoke(context=context)

    async def close(self) -> None:
        """Close owned HTTP/auth collaborators, leaving borrowed collaborators usable."""
        try:
            if self._owns_api_client:
                await self._api_client.close()
        finally:
            if self._owns_google_auth and self._google_auth is not None:
                await self._google_auth.close()

    @staticmethod
    def _validate_arguments(*, action_id: str, arguments: Mapping[str, object]) -> BaseModel:
        """Reject unknown actions and invalid inputs without echoing rejected content."""
        model = _INPUTS.get(action_id)
        if model is None:
            raise UnknownConnectorActionError("unknown_drive_docs_action")
        try:
            return model.model_validate(arguments)
        except ValidationError:
            raise ConnectorConfigError("invalid_drive_docs_arguments") from None

    async def prepare_action(
        self, *, context: ConnectorExecutionContextDAO, action_id: str, arguments: Mapping[str, object]
    ) -> AdapterPreparedActionDAO:
        """Validate and freeze complete previews without any provider I/O.

        Args:
            context: Current grants and binding, used by the compound folder-scope guard.
            action_id: One of the five catalog action identifiers.
            arguments: Untrusted arguments validated by the corresponding request DAO.
        Returns:
            Immutable arguments, wire steps and full preview for foundation finalization.
        Raises:
            UnknownConnectorActionError: The action is not in this adapter's catalog.
            ConnectorConfigError: Arguments are malformed.
            ConnectorScopeError: A requested folder move lacks a Drive write grant.
        """
        request = self._validate_arguments(action_id=action_id, arguments=arguments)
        steps: tuple[WirePlanStepDAO, ...] = ()
        fields: dict[str, str] = {
            key.replace("_", " ").title(): str(value)
            for key, value in request.model_dump().items()
            if value is not None
        }
        body: Optional[str] = None
        headline: str
        if isinstance(request, GoogleDocsCreateRequestDAO):
            request.ensure_folder_scope(granted_scopes=context.connection.granted_scopes)
            steps = self._create_steps(request=request)
            plan = _canonical(
                value={"plan_version": 1, "steps": [step.model_dump(mode="json") for step in steps]}
            )
            headline = f"Create Google Doc '{request.title}'"
            fields = {"Title": request.title, "Has Initial Text": str(bool(request.initial_text))}
            if request.folder_id is not None:
                fields.update(
                    {
                        "Folder ID": request.folder_id,
                        "Move Behavior": "Moves new document into target folder (removes initial default parent). Moving into a shared folder may inherit that folder's sharing permissions.",
                        "Folder Scope Note": "Under drive.file, the target folder must be app-authorized.",
                    }
                )
            body = request.initial_text
        elif isinstance(request, GoogleDocsEditRequestDAO):
            plan = self._edit_plan(request=request)
            headline = f"Edit Google Doc {request.document_id} ({len(request.operations)} ops, rev {request.expected_revision_id})"
            fields = {
                "Document ID": request.document_id,
                "Expected Revision ID": request.expected_revision_id,
                "Target Tab": (
                    "ALL TABS (explicit replace_all_tabs=True)"
                    if request.replace_all_tabs
                    else (request.tab_id or "First tab (default)")
                ),
                "Operation Count": str(len(request.operations)),
            }
            body = _canonical(value=[operation.model_dump(mode="json") for operation in request.operations])
        else:
            plan = _canonical(value={"action_id": action_id, "arguments": request.model_dump(mode="json")})
            headline = (
                "Search Google Drive files"
                if isinstance(request, GoogleDriveSearchRequestDAO)
                else (
                    f"Read Google Drive file {request.file_id}"
                    if isinstance(request, GoogleDriveReadFileRequestDAO)
                    else f"Read Google Doc {getattr(request, 'document_id')}"
                )
            )
        return self._prepared(
            action_id=action_id,
            request=request,
            plan=plan,
            steps=steps,
            headline=headline,
            fields=fields,
            body=body,
        )

    def _create_steps(self, *, request: GoogleDocsCreateRequestDAO) -> tuple[WirePlanStepDAO, ...]:
        """Freeze trusted destinations and permit only documented response slots."""
        docs: str = self._api_client.docs_base_url
        drive: str = self._api_client.drive_base_url
        steps = [
            WirePlanStepDAO(
                step_id="create_document",
                method="POST",
                target_template=f"{docs}/documents",
                body_json=_canonical(value={"title": request.title}),
            )
        ]
        if request.initial_text:
            steps.append(
                WirePlanStepDAO(
                    step_id="insert_initial_text",
                    method="POST",
                    target_template=f"{docs}/documents/{{created_document_id}}:batchUpdate",
                    body_json=_canonical(
                        value={
                            "requests": [
                                {"insertText": {"location": {"index": 1}, "text": request.initial_text}}
                            ],
                            "writeControl": {"requiredRevisionId": "{post_create_revision_id}"},
                        }
                    ),
                    allowed_response_bindings=("created_document_id", "post_create_revision_id"),
                )
            )
        if request.folder_id is not None:
            steps.extend(
                (
                    WirePlanStepDAO(
                        step_id="fetch_initial_parents",
                        method="GET",
                        target_template=f"{drive}/files/{{created_document_id}}?fields=parents,webViewLink&supportsAllDrives=true",
                        body_json="{}",
                        allowed_response_bindings=("created_document_id",),
                    ),
                    WirePlanStepDAO(
                        step_id="move_to_folder",
                        method="PATCH",
                        target_template=f"{drive}/files/{{created_document_id}}?addParents={request.folder_id}&supportsAllDrives=true&fields=id,parents,webViewLink",
                        body_json="{}",
                        allowed_response_bindings=("created_document_id", "initial_parent_ids"),
                    ),
                )
            )
        return tuple(steps)

    @staticmethod
    def _prepared(
        *,
        action_id: str,
        request: BaseModel,
        plan: str,
        steps: tuple[WirePlanStepDAO, ...],
        headline: str,
        fields: dict[str, str],
        body: Optional[str],
    ) -> AdapterPreparedActionDAO:
        """Describe full content without applying the deferred confirmation policy cap."""
        sections: tuple[ConfirmationPreviewContentSectionDAO, ...] = ()
        if body is not None:
            sections = (
                ConfirmationPreviewContentSectionDAO(
                    title="Content",
                    content=body,
                    content_format="operations" if action_id == "google_docs_edit_document" else "plain",
                    char_count=len(body),
                    byte_count=len(body.encode()),
                    content_sha256=hashlib.sha256(body.encode()).hexdigest(),
                ),
            )
        display: str = (
            headline
            + "".join(key + value for key, value in fields.items())
            + ("Content" + body if body is not None else "")
        )
        return AdapterPreparedActionDAO(
            connector_id="google_drive_docs",
            action_id=action_id,
            canonical_arguments_json=_canonical(value=request.model_dump(mode="json")),
            wire_plan_json=plan,
            wire_plan_steps=steps,
            audit_summary_redacted=headline[:512],
            confirmation_preview=ActionConfirmationPreviewDAO(
                headline=headline,
                target_fields=tuple(
                    ConfirmationPreviewFieldDAO(label=key, value=value) for key, value in fields.items()
                ),
                content_sections=sections,
                total_chars=len(display),
                total_bytes=len(display.encode()),
                is_oversized=len(display) > 65536,
            ),
        )

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Dispatch an integrity-checked plan once, retaining recovery IDs on error/cancel.

        Permission admission and durable auditing belong to ConnectorService.
        Every mutation updates its exact per-call context accumulator before later
        I/O; exceptions also retain a detached recovery snapshot for direct callers.

        Args:
            context: Admitted connection, binding and credential; never read from storage here.
            action_id: Catalog action to dispatch.
            arguments: Raw read arguments only; mutually exclusive with prepared_action.
            prepared_action: Finalized immutable plan, mandatory for mutations.
        Returns:
            Read data or truthful mutation outcome with known recovery identifiers.
        Raises:
            ConnectorConfigError: Invalid arguments, dispatch split or frozen plan.
            ConnectorStaleAuthorizationError: Prepared bytes fail integrity verification.
            ConnectorError: Provider/auth/scope/conflict failure, retaining known recovery IDs.
            asyncio.CancelledError: Propagates with known recovery IDs and no retry.
        """
        if action_id not in _INPUTS:
            raise UnknownConnectorActionError("unknown_drive_docs_action")
        PreparedActionDAO.validate_dispatch_contract(
            action_class=ConnectorActionClass.READ if action_id in _READS else ConnectorActionClass.MUTATING,
            arguments=arguments,
            prepared_action=prepared_action,
        )
        if prepared_action is not None:
            prepared_action.verify_integrity()
            if prepared_action.connector_id != "google_drive_docs" or prepared_action.action_id != action_id:
                raise ConnectorConfigError("prepared_action_mismatch")
            arguments = json.loads(prepared_action.canonical_arguments_json)
        request = self._validate_arguments(action_id=action_id, arguments=arguments or {})
        token: str = context.credential.access_token or ""
        reconciliation_ids: dict[str, str] = context.reconciliation_ids
        try:
            if isinstance(request, GoogleDocsCreateRequestDAO):
                assert prepared_action is not None
                expected = _canonical(
                    value={
                        "plan_version": 1,
                        "steps": [step.model_dump(mode="json") for step in prepared_action.wire_plan_steps],
                    }
                )
                if (
                    prepared_action.wire_plan_json != expected
                    or prepared_action.wire_plan_steps != self._create_steps(request=request)
                ):
                    raise ConnectorConfigError("invalid_create_plan")
                request.ensure_folder_scope(granted_scopes=context.connection.granted_scopes)
                execution = await self._api_client.execute_create_plan(
                    access_token=token,
                    request=request,
                    wire_plan_steps=prepared_action.wire_plan_steps,
                    reconciliation_ids=reconciliation_ids,
                )
                return ConnectorActionResultDAO(
                    connector_id="google_drive_docs",
                    action_id=action_id,
                    summary=execution.result.detail_outcome,
                    data=execution.result.model_dump(mode="json"),
                    write_outcome=execution.write_outcome,
                    reconciliation_ids=reconciliation_ids,
                )
            if isinstance(request, GoogleDocsEditRequestDAO):
                assert prepared_action is not None
                if prepared_action.wire_plan_json != self._edit_plan(request=request):
                    raise ConnectorConfigError("invalid_edit_plan")
                edited = await self._api_client.execute_edit_batch(
                    access_token=token,
                    document_id=request.document_id,
                    expected_revision_id=request.expected_revision_id,
                    tab_id=request.tab_id,
                    replace_all_tabs=request.replace_all_tabs,
                    operation_count=len(request.operations),
                    wire_plan_json=prepared_action.wire_plan_json,
                    reconciliation_ids=reconciliation_ids,
                )
                return ConnectorActionResultDAO(
                    connector_id="google_drive_docs",
                    action_id=action_id,
                    summary=f"Edited Google Doc {request.document_id}",
                    data=edited.model_dump(mode="json"),
                    reconciliation_ids=reconciliation_ids,
                )
            if prepared_action is not None and prepared_action.wire_plan_json != _canonical(
                value={"action_id": action_id, "arguments": request.model_dump(mode="json")}
            ):
                raise ConnectorConfigError("invalid_read_plan")
            output: BaseModel = await self._execute_read(context=context, request=request)
            return ConnectorActionResultDAO(
                connector_id="google_drive_docs",
                action_id=action_id,
                summary=action_id,
                data=output.model_dump(mode="json"),
            )
        except (ConnectorError, asyncio.CancelledError) as error:
            setattr(error, "reconciliation_ids", dict(reconciliation_ids))
            raise

    async def _execute_read(self, *, context: ConnectorExecutionContextDAO, request: BaseModel) -> BaseModel:
        """Dispatch validated read inputs; config owns the omitted shared-drive preference."""
        token: str = context.credential.access_token or ""
        scopes: tuple[str, ...] = context.connection.granted_scopes
        if isinstance(request, GoogleDriveSearchRequestDAO):
            config = GoogleDriveDocsConfigDAO.model_validate(context.binding.config)
            shared: bool = (
                request.include_shared_drives
                if request.include_shared_drives is not None
                else config.default_include_shared_drives
            )
            return await self._api_client.search_files(
                access_token=token, request=request, include_shared_drives=shared, granted_scopes=scopes
            )
        if isinstance(request, GoogleDriveReadFileRequestDAO):
            return await self._api_client.read_file(
                access_token=token, request=request, granted_scopes=scopes
            )
        if isinstance(request, GoogleDocsReadRequestDAO):
            return await self._api_client.read_document(
                access_token=token, request=request, granted_scopes=scopes
            )
        raise ConnectorConfigError("invalid_read_action")

    @staticmethod
    def _edit_plan(*, request: GoogleDocsEditRequestDAO) -> str:
        """Translate sequential operations without deriving coordinates from rendered text."""
        operations: list[dict[str, object]] = []
        tab: dict[str, str] = {"tabId": request.tab_id} if request.tab_id is not None else {}
        for operation in request.operations:
            if isinstance(operation, AppendTextOpDAO):
                operations.append(
                    {"insertText": {"endOfSegmentLocation": {"segmentId": "", **tab}, "text": operation.text}}
                )
            elif isinstance(operation, InsertTextAtIndexOpDAO):
                operations.append(
                    {"insertText": {"location": {"index": operation.index, **tab}, "text": operation.text}}
                )
            elif isinstance(operation, DeleteContentRangeOpDAO):
                operations.append(
                    {
                        "deleteContentRange": {
                            "range": {
                                "startIndex": operation.start_index,
                                "endIndex": operation.end_index,
                                **tab,
                            }
                        }
                    }
                )
            elif isinstance(operation, ReplaceAllTextOpDAO):
                replacement: dict[str, object] = {
                    "containsText": {"text": operation.find_text, "matchCase": operation.match_case},
                    "replaceText": operation.replace_text,
                }
                if request.tab_id is not None:
                    replacement["tabsCriteria"] = {"tabIds": [request.tab_id]}
                operations.append({"replaceAllText": replacement})
        return _canonical(
            value={
                "requests": operations,
                "writeControl": {"requiredRevisionId": request.expected_revision_id},
            }
        )
