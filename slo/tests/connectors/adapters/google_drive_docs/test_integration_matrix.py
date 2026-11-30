"""Drive/Docs acceptance matrices through the real tool, executor, service, TUI and SQLite path.

Acceptance map (112.a.4 §8): A11(a) all five tools bound and executed with omitted defaults, plus
schema- and DAO-invalid calls with zero provider I/O; A8(b)/A10 real SloTUI full preview with
Escape/Deny/Approve for create and edit, headless and oversized rules; A3(c) token-only refresh versus
security-changing Stage B races; A9 durable partial/uncertain/reauth audit outcomes; A10(e) revision
conflict truth. Only Google HTTP and the LLM are replaced.
"""

from __future__ import annotations


import json
from collections.abc import Mapping
from pathlib import Path
from typing import Optional

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel, ConfigDict, Field

from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
from src.connectors.adapters.google_drive_docs.dao import SCOPE_DRIVE_READONLY
from src.connectors.dao import (
    ActionPolicyMode,
    AdapterPreparedActionDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    RefreshResultDAO,
)
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.service import ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from tests.connectors.adapters.google_drive_docs._google_pilot import (
    ApprovingConfirmationGate,
    AuditRowDAO,
    ConfirmationDecision,
    build_google_service,
    invoke_tool,
    missing_painted_text,
    read_audit_rows,
    run_google_tui,
    scripted_tool_turns,
    seed_google_connection,
)

DRIVE_DEFAULT_SCOPES: tuple[str, ...] = GoogleDriveDocsConnectorAdapter().descriptor().default_scopes
_DOCUMENT_ID: str = "doc_1234567890"
_FOLDER_ID: str = "folder_1234567890"
_ROOT_ID: str = "root_1234567890"
_OVERSIZED_TEXT: str = "y" * 70_000
_DOCUMENT: dict[str, object] = {
    "documentId": _DOCUMENT_ID,
    "title": "Plan",
    "revisionId": "revision-1",
    "tabs": [
        {
            "tabProperties": {"tabId": "t.0", "title": "Main", "index": 0},
            "documentTab": {
                "body": {
                    "content": [
                        {
                            "startIndex": 1,
                            "endIndex": 6,
                            "paragraph": {"elements": [{"textRun": {"content": "old\n"}}]},
                        }
                    ]
                }
            },
        }
    ],
}


class DriveCallDAO(BaseModel):
    """One request observed at the local Drive/Docs HTTP boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str = Field(description="HTTP method.")
    path: str = Field(description="Request path.")
    query: dict[str, str] = Field(description="Decoded query parameters.")
    body: Optional[object] = Field(description="Decoded JSON body, if any.")
    authorization: str = Field(description="Bearer header actually sent.")


class LocalDriveServer:
    """Serve Drive v3 and Docs v1 shapes; individual steps may be told to fail with a status."""

    def __init__(self, *, failures: Optional[Mapping[str, int]] = None, echo_token: bool = False) -> None:
        """Configure per-step failure statuses: body, parents, move, edit."""
        self.calls: list[DriveCallDAO] = []
        self._failures: dict[str, int] = dict(failures or {})
        self._echo_token: bool = echo_token

    @property
    def writes(self) -> list[DriveCallDAO]:
        """Return POST and PATCH requests only."""
        return [call for call in self.calls if call.method in {"POST", "PATCH"}]

    def application(self) -> web.Application:
        """Route every Drive/Docs path to this recorder."""
        application = web.Application()
        application.router.add_route("*", "/{path:.*}", self._handle)
        return application

    def _failure(self, *, step: str, authorization: str) -> Optional[web.Response]:
        """Return the configured failure for one step, optionally echoing the bearer token."""
        status: Optional[int] = self._failures.get(step)
        if status is None:
            return None
        if status == 400:
            return web.json_response(
                {"error": {"status": "FAILED_PRECONDITION", "message": "requiredRevisionId mismatch"}},
                status=400,
            )
        detail: str = authorization if self._echo_token else "failure"
        return web.json_response({"error": {"status": "FAILURE", "message": detail}}, status=status)

    async def _handle(self, request: web.Request) -> web.Response:
        """Record, then answer like Google for the requested resource."""
        body: Optional[object] = await request.json() if request.can_read_body else None
        authorization: str = request.headers.get("Authorization", "")
        self.calls.append(
            DriveCallDAO(
                method=request.method,
                path=request.path,
                query=dict(request.query),
                body=body,
                authorization=authorization,
            )
        )
        if request.path == "/v1/documents" and request.method == "POST":
            return web.json_response({"documentId": _DOCUMENT_ID, "revisionId": "revision-1"})
        if request.path.endswith(":batchUpdate"):
            is_initial_body: bool = (
                isinstance(body, dict)
                and "insertText" in json.dumps(body)
                and ("location" in json.dumps(body) and '"index": 1' in json.dumps(body))
            )
            step: str = "body" if is_initial_body else "edit"
            return self._failure(step=step, authorization=authorization) or web.json_response(
                {
                    "writeControl": {"requiredRevisionId": "revision-2"},
                    "replies": [{"replaceAllText": {"occurrencesChanged": 2}}],
                }
            )
        if request.path.startswith("/v1/documents/"):
            return web.json_response(_DOCUMENT)
        if request.method == "PATCH":
            return self._failure(step="move", authorization=authorization) or web.json_response(
                {"id": _DOCUMENT_ID, "parents": [_FOLDER_ID], "webViewLink": "https://docs.example/doc"}
            )
        if request.path == f"/drive/v3/files/{_DOCUMENT_ID}":
            return self._failure(step="parents", authorization=authorization) or web.json_response(
                {"parents": [_ROOT_ID], "webViewLink": "https://docs.example/doc"}
            )
        if request.path == "/drive/v3/files":
            return web.json_response(
                {"files": [{"id": "file_1234567890", "name": "Notes", "mimeType": "text/plain"}]}
            )
        if request.query.get("alt") == "media":
            return web.Response(text="Notes body")
        return web.json_response(
            {"id": "file_1234567890", "name": "Notes", "mimeType": "text/plain", "size": "10"}
        )


class RecordingDriveAdapter(GoogleDriveDocsConnectorAdapter):
    """Production Drive/Docs adapter recording preparations, with scripted third-party refresh."""

    def __init__(self, *, base_url: str) -> None:
        """Address the production client at the local Drive and Docs origins."""
        super().__init__(
            api_client=GoogleDriveDocsAPIClient(
                drive_base_url=f"{base_url}/drive/v3", docs_base_url=f"{base_url}/v1"
            )
        )
        self.prepare_count: int = 0
        self.refresh_outcomes: list[RefreshResultDAO] = []

    async def prepare_action(
        self, *, context: ConnectorExecutionContextDAO, action_id: str, arguments: Mapping[str, object]
    ) -> AdapterPreparedActionDAO:
        """Count one production preparation."""
        self.prepare_count += 1
        return await super().prepare_action(context=context, action_id=action_id, arguments=arguments)

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Return the next scripted Google refresh outcome, else keep the credential."""
        if not self.refresh_outcomes:
            return RefreshResultDAO(credential=context.credential)
        return self.refresh_outcomes.pop(0)


def audit_tuples(*, rows: list[AuditRowDAO]) -> list[tuple[str, str, str]]:
    """Project audit rows to (action, decision, outcome)."""
    return [(row.action_id, row.decision, row.outcome) for row in rows]


async def drive_tools(
    *, service: ConnectorService, gate_holder: ConfirmationGateHolder
) -> dict[str, BaseTool]:
    """Build the production connector tools for every active binding."""
    return {
        tool.name: tool
        for tool in ConnectorToolFactory.build_active_tools(service=service, gate_holder=gate_holder)
    }


_CREATE_ARGUMENTS: dict[str, object] = {
    "title": "Plan 日本",
    "initial_text": "Line one\nLine two",
    "folder_id": _FOLDER_ID,
}
_EDIT_OPERATIONS: list[dict[str, object]] = [
    {"op": "replace_all_text", "find_text": "old", "replace_text": "new 日本", "match_case": True}
]
_EDIT_ARGUMENTS: dict[str, object] = {
    "document_id": _DOCUMENT_ID,
    "expected_revision_id": "revision-1",
    "tab_id": "t.0",
    "operations": _EDIT_OPERATIONS,
}
_MUTATION_CASES: dict[str, tuple[str, dict[str, object], tuple[str, ...]]] = {
    "create": (
        "google_docs_create_document",
        _CREATE_ARGUMENTS,
        (
            "Create Google Doc 'Plan 日本'",
            "Title: Plan 日本",
            "Has Initial Text: True",
            f"Folder ID: {_FOLDER_ID}",
            "Move Behavior: Moves new document into target folder (removes initial default parent). "
            "Moving into a shared folder may inherit that folder's sharing permissions.",
            "Folder Scope Note: Under drive.file, the target folder must be app-authorized.",
            "Line one",
            "Line two",
        ),
    ),
    "edit": (
        "google_docs_edit_document",
        _EDIT_ARGUMENTS,
        (
            f"Edit Google Doc {_DOCUMENT_ID} (1 ops, rev revision-1)",
            f"Document ID: {_DOCUMENT_ID}",
            "Expected Revision ID: revision-1",
            "Target Tab: t.0",
            "Operation Count: 1",
            json.dumps(_EDIT_OPERATIONS, separators=(",", ":"), ensure_ascii=False, sort_keys=True),
        ),
    ),
}


async def test_all_five_drive_tools_execute_with_omitted_defaults_through_service_and_sqlite(
    tmp_path: Path,
) -> None:
    """Every bound tool reaches its exact REST call with documented defaults and a durable audit."""
    drive: LocalDriveServer = LocalDriveServer()
    gate: ApprovingConfirmationGate = ApprovingConfirmationGate()
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        calls: dict[str, dict[str, object]] = {
            "google_drive_search_files": {},
            "google_drive_read_file": {"file_id": "file_1234567890"},
            "google_docs_read_document": {"document_id": _DOCUMENT_ID},
            "google_docs_create_document": {"title": "Title only"},
            "google_docs_edit_document": {
                "document_id": _DOCUMENT_ID,
                "expected_revision_id": "revision-1",
                "operations": [{"op": "append_text", "text": "tail"}],
            },
        }
        try:
            tools = await drive_tools(service=service, gate_holder=ConfirmationGateHolder(gate=gate))
            assert set(tools) == set(calls)
            messages: list[ToolMessage] = [
                await invoke_tool(tool=tools[name], tool_call_id=f"default-{name}", arguments=arguments)
                for name, arguments in calls.items()
            ]
        finally:
            await service.close()

    assert [message.status for message in messages] == ["success"] * 5
    assert [json.loads(str(message.content))["action_id"] for message in messages] == list(calls)
    search = next(call for call in drive.calls if call.path == "/drive/v3/files")
    assert search.query == {
        "q": "trashed = false",
        "pageSize": "20",
        "orderBy": "modifiedTime desc",
        "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType,modifiedTime,size,webViewLink,trashed,parents)",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "false",
        "corpora": "user",
    }
    docs_read = next(call for call in drive.calls if call.path == f"/v1/documents/{_DOCUMENT_ID}")
    assert docs_read.query == {
        "includeTabsContent": "true",
        "suggestionsViewMode": "DEFAULT_FOR_CURRENT_ACCESS",
    }
    assert [(call.method, call.path, call.body) for call in drive.writes] == [
        ("POST", "/v1/documents", {"title": "Title only"}),
        (
            "POST",
            f"/v1/documents/{_DOCUMENT_ID}:batchUpdate",
            {
                "requests": [{"insertText": {"endOfSegmentLocation": {"segmentId": ""}, "text": "tail"}}],
                "writeControl": {"requiredRevisionId": "revision-1"},
            },
        ),
    ]
    assert adapter.prepare_count == 2 and len(gate.requests) == 2
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [
        ("google_drive_search_files", "allowed", "succeeded"),
        ("google_drive_read_file", "allowed", "succeeded"),
        ("google_docs_read_document", "allowed", "succeeded"),
        ("google_docs_create_document", "confirmed", "succeeded"),
        ("google_docs_edit_document", "confirmed", "succeeded"),
    ]


_INVALID_CASES: dict[str, tuple[dict[str, object], dict[str, object], dict[str, object]]] = {
    "google_drive_search_files": ({"unexpected": 1}, {"page_size": "x"}, {"folder_id": "../evil"}),
    "google_drive_read_file": (
        {"file_id": "file_1234567890", "unexpected": 1},
        {"file_id": 5},
        {"file_id": "../evil"},
    ),
    "google_docs_read_document": (
        {"document_id": _DOCUMENT_ID, "unexpected": 1},
        {"document_id": []},
        {"document_id": "short"},
    ),
    "google_docs_create_document": ({"title": "T", "unexpected": 1}, {"title": 3}, {"title": "   "}),
    "google_docs_edit_document": (
        {**_EDIT_ARGUMENTS, "unexpected": 1},
        {**_EDIT_ARGUMENTS, "operations": [{"op": "unknown", "text": "x"}]},
        {
            **_EDIT_ARGUMENTS,
            "tab_id": None,
            "replace_all_tabs": True,
            "operations": [{"op": "append_text", "text": "x"}],
        },
    ),
}


@pytest.mark.parametrize("action_id", list(_INVALID_CASES))
@pytest.mark.parametrize("invalid", ["extra_argument", "wrong_type_or_union_tag", "domain_guard"])
async def test_drive_tool_rejects_invalid_arguments_without_provider_io(
    *, tmp_path: Path, action_id: str, invalid: str
) -> None:
    """Schema-invalid calls stop at the tool; DAO-only violations (incl. replace_all_tabs) fail with 0 HTTP."""
    extra, wrong_type, domain_guard = _INVALID_CASES[action_id]
    arguments: dict[str, object] = {
        "extra_argument": extra,
        "wrong_type_or_union_tag": wrong_type,
        "domain_guard": domain_guard,
    }[invalid]
    drive: LocalDriveServer = LocalDriveServer()
    gate: ApprovingConfirmationGate = ApprovingConfirmationGate()
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        try:
            tools = await drive_tools(service=service, gate_holder=ConfirmationGateHolder(gate=gate))
            message: ToolMessage = await invoke_tool(
                tool=tools[action_id], tool_call_id=f"{action_id}-{invalid}", arguments=arguments
            )
        finally:
            await service.close()

    assert message.status == "error"
    assert drive.calls == [] and gate.requests == []
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    if invalid != "domain_guard":
        assert rows == [] and adapter.prepare_count == 0
        return
    assert [(row.action_id, row.outcome) for row in rows] == [(action_id, "failed")]
    assert "evil" not in rows[0].summary_redacted
    assert adapter.prepare_count == (
        1 if action_id.startswith("google_docs_c") or action_id.endswith("edit_document") else 0
    )


@pytest.mark.parametrize("size", [(80, 24), (60, 15)])
@pytest.mark.parametrize("operation", ["create", "edit"])
async def test_drive_mutation_modal_paints_full_preview_and_only_approval_dispatches_frozen_plan(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], operation: str
) -> None:
    """Escape and Deny send nothing; Approve sends exactly the frozen create plan or guarded edit."""
    action_id, arguments, expected_lines = _MUTATION_CASES[operation]
    drive: LocalDriveServer = LocalDriveServer()
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        decisions: tuple[ConfirmationDecision, ...] = ("escape", "deny", "approve")
        model = scripted_tool_turns(
            calls=[(action_id, dict(arguments), f"{operation}-{decision}") for decision in decisions]
        )
        try:
            async with run_google_tui(
                workdir=tmp_path, service=service, model=model, size=size, monkeypatch=monkeypatch
            ) as journey:
                for decision in decisions:
                    await journey.submit_prompt(text=f"{decision} the {operation}")
                    screen = await journey.await_confirmation()
                    painted: str = await journey.painted_preview(screen=screen)
                    missing = missing_painted_text(painted=painted, expected=expected_lines)
                    assert missing == [], (missing, painted)
                    await journey.settle(screen=screen, decision=decision)
                    if decision != "approve":
                        assert drive.calls == []
        finally:
            await service.close()

    assert adapter.prepare_count == 3
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [
        (action_id, "denied_user", "blocked"),
        (action_id, "denied_user", "blocked"),
        (action_id, "confirmed", "succeeded"),
    ]
    if operation == "edit":
        assert [(call.method, call.path, call.body) for call in drive.calls] == [
            (
                "POST",
                f"/v1/documents/{_DOCUMENT_ID}:batchUpdate",
                {
                    "requests": [
                        {
                            "replaceAllText": {
                                "containsText": {"text": "old", "matchCase": True},
                                "replaceText": "new 日本",
                                "tabsCriteria": {"tabIds": ["t.0"]},
                            }
                        }
                    ],
                    "writeControl": {"requiredRevisionId": "revision-1"},
                },
            )
        ]
        return
    assert [(call.method, call.path) for call in drive.calls] == [
        ("POST", "/v1/documents"),
        ("POST", f"/v1/documents/{_DOCUMENT_ID}:batchUpdate"),
        ("GET", f"/drive/v3/files/{_DOCUMENT_ID}"),
        ("PATCH", f"/drive/v3/files/{_DOCUMENT_ID}"),
    ]
    assert drive.calls[0].body == {"title": "Plan 日本"}
    assert drive.calls[1].body == {
        "requests": [{"insertText": {"location": {"index": 1}, "text": "Line one\nLine two"}}],
        "writeControl": {"requiredRevisionId": "revision-1"},
    }
    assert drive.calls[3].query["addParents"] == _FOLDER_ID
    assert drive.calls[3].query["removeParents"] == _ROOT_ID


@pytest.mark.parametrize("operation", ["create", "edit"])
@pytest.mark.parametrize(
    "rule", ["headless_confirm", "headless_allow", "oversized_confirm", "oversized_allow"]
)
async def test_drive_mutation_headless_and_oversized_rules(
    *, tmp_path: Path, operation: str, rule: str
) -> None:
    """Headless CONFIRM never prepares; the preview cap blocks only CONFIRM; explicit ALLOW dispatches."""
    action_id, base_arguments, _expected_lines = _MUTATION_CASES[operation]
    oversized: bool = rule.startswith("oversized")
    arguments: dict[str, object] = dict(base_arguments)
    if oversized and operation == "create":
        arguments.update({"initial_text": _OVERSIZED_TEXT, "folder_id": None})
    if oversized and operation == "edit":
        arguments["operations"] = [{**_EDIT_OPERATIONS[0], "replace_text": _OVERSIZED_TEXT}]
    gate: ApprovingConfirmationGate = ApprovingConfirmationGate()
    drive: LocalDriveServer = LocalDriveServer()
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        try:
            if rule.endswith("allow"):
                await service.set_policy(
                    connector_id="google_drive_docs", action_id=action_id, mode=ActionPolicyMode.ALLOW
                )
            tools = await drive_tools(
                service=service,
                gate_holder=ConfirmationGateHolder(gate=gate if rule == "oversized_confirm" else None),
            )
            message: ToolMessage = await invoke_tool(
                tool=tools[action_id], tool_call_id=f"{operation}-{rule}", arguments=arguments
            )
        finally:
            await service.close()

    expected: dict[str, tuple[str, str, int]] = {
        "headless_confirm": ("denied_headless", "blocked", 0),
        "headless_allow": ("allowed", "succeeded", 1),
        "oversized_confirm": ("denied_oversized", "blocked", 1),
        "oversized_allow": ("allowed", "succeeded", 1),
    }
    decision, outcome, prepares = expected[rule]
    assert message.status == ("success" if outcome == "succeeded" else "error")
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [(action_id, decision, outcome)]
    assert adapter.prepare_count == prepares and gate.requests == []
    if outcome == "blocked":
        assert drive.calls == []
        return
    assert drive.writes != []
    if oversized:
        sent_text: str = json.dumps([call.body for call in drive.writes], ensure_ascii=False)
        assert _OVERSIZED_TEXT in sent_text


@pytest.mark.parametrize("change", ["token_only_refresh", "reduced_scope_refresh", "policy_denied"])
async def test_drive_stage_b_change_keeps_token_only_approval_and_rejects_security_changes(
    *, tmp_path: Path, change: str
) -> None:
    """A3(c)/A8: token-only rotation during approval edits with the new token; grant or policy change is stale."""
    drive: LocalDriveServer = LocalDriveServer()
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        connection, credential = await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        adapter.refresh_outcomes.append(
            RefreshResultDAO(
                credential=credential.model_copy(
                    update={
                        "access_token": "rotated-access-token",
                        "credential_version": credential.credential_version + 1,
                    }
                ),
                granted_scopes=(SCOPE_DRIVE_READONLY,) if change == "reduced_scope_refresh" else None,
            )
        )

        async def change_during_approval() -> None:
            """Publish the committed change while the operator decides."""
            if change == "policy_denied":
                await service.set_policy(
                    connector_id="google_drive_docs",
                    action_id="google_docs_edit_document",
                    mode=ActionPolicyMode.DENY,
                )
                return
            await service.refresh(connector_id="google_drive_docs")

        gate = ApprovingConfirmationGate(before_approval=change_during_approval)
        try:
            tools = await drive_tools(service=service, gate_holder=ConfirmationGateHolder(gate=gate))
            message: ToolMessage = await invoke_tool(
                tool=tools["google_docs_edit_document"],
                tool_call_id=f"stage-b-{change}",
                arguments=_EDIT_ARGUMENTS,
            )
            stored, _stored_credential, _bindings = await repository.find_by_provider_full(
                provider_key="google"
            )
        finally:
            await service.close()

    assert len(gate.requests) == 1 and stored is not None
    if change == "token_only_refresh":
        assert message.status == "success"
        assert [call.authorization for call in drive.writes] == ["Bearer rotated-access-token"]
        assert (stored.security_version, stored.credential_version) == (
            connection.security_version,
            connection.credential_version + 1,
        )
        return
    assert message.status == "error" and drive.calls == []
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [
        ("google_docs_edit_document", "denied_stale", "blocked")
    ]


@pytest.mark.parametrize(
    "failure,expected_outcome,expected_paths",
    [
        ("body_server_error", "uncertain", ("POST /v1/documents", "POST batchUpdate")),
        ("parents_server_error", "partial", ("POST /v1/documents", "POST batchUpdate", "GET parents")),
        (
            "move_not_found",
            "partial",
            ("POST /v1/documents", "POST batchUpdate", "GET parents", "PATCH move"),
        ),
        (
            "move_server_error",
            "uncertain",
            ("POST /v1/documents", "POST batchUpdate", "GET parents", "PATCH move"),
        ),
    ],
)
async def test_drive_create_post_step_failures_audit_truthful_outcomes_with_recovery_ids(
    *, tmp_path: Path, failure: str, expected_outcome: str, expected_paths: tuple[str, ...]
) -> None:
    """A9: each post-create failure stops later steps, never deletes, and durably audits its exact truth."""
    status_by_step: dict[str, dict[str, int]] = {
        "body_server_error": {"body": 500},
        "parents_server_error": {"parents": 500},
        "move_not_found": {"move": 404},
        "move_server_error": {"move": 503},
    }
    drive: LocalDriveServer = LocalDriveServer(failures=status_by_step[failure])
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        try:
            await service.set_policy(
                connector_id="google_drive_docs",
                action_id="google_docs_create_document",
                mode=ActionPolicyMode.ALLOW,
            )
            tools = await drive_tools(service=service, gate_holder=ConfirmationGateHolder())
            message: ToolMessage = await invoke_tool(
                tool=tools["google_docs_create_document"], tool_call_id=failure, arguments=_CREATE_ARGUMENTS
            )
        finally:
            await service.close()

    labels: dict[tuple[str, str], str] = {
        ("POST", "/v1/documents"): "POST /v1/documents",
        ("POST", f"/v1/documents/{_DOCUMENT_ID}:batchUpdate"): "POST batchUpdate",
        ("GET", f"/drive/v3/files/{_DOCUMENT_ID}"): "GET parents",
        ("PATCH", f"/drive/v3/files/{_DOCUMENT_ID}"): "PATCH move",
    }
    assert tuple(labels[(call.method, call.path)] for call in drive.calls) == expected_paths
    assert not any(call.method == "DELETE" for call in drive.calls)
    result: dict[str, object] = json.loads(str(message.content))
    assert result["write_outcome"] == expected_outcome
    last_known_revision_id: str = "revision-1" if failure == "body_server_error" else "revision-2"
    assert result["reconciliation_ids"] == {
        "document_id": _DOCUMENT_ID,
        "last_known_revision_id": last_known_revision_id,
    }
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    assert audit_tuples(rows=rows) == [("google_docs_create_document", "allowed", expected_outcome)]
    assert f'"document_id":"{_DOCUMENT_ID}"' in rows[0].summary_redacted


async def test_drive_edit_server_error_is_uncertain_once_and_never_echoes_the_token(tmp_path: Path) -> None:
    """A10(f)/A11(c): one batchUpdate, uncertain audit with recovery IDs, provider-echoed token scrubbed."""
    drive: LocalDriveServer = LocalDriveServer(failures={"edit": 500}, echo_token=True)
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        try:
            await service.set_policy(
                connector_id="google_drive_docs",
                action_id="google_docs_edit_document",
                mode=ActionPolicyMode.ALLOW,
            )
            tools = await drive_tools(service=service, gate_holder=ConfirmationGateHolder())
            message: ToolMessage = await invoke_tool(
                tool=tools["google_docs_edit_document"], tool_call_id="edit-500", arguments=_EDIT_ARGUMENTS
            )
        finally:
            await service.close()

    assert message.status == "error" and len(drive.writes) == 1
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    assert audit_tuples(rows=rows) == [("google_docs_edit_document", "allowed", "uncertain")]
    assert '"document_id":"doc_1234567890"' in rows[0].summary_redacted
    assert '"last_known_revision_id":"revision-1"' in rows[0].summary_redacted
    for secret in ("old-access-token", "old-refresh-token"):
        assert secret not in rows[0].summary_redacted and secret not in str(message.content)


@pytest.mark.parametrize("colliding_inputs", [False, True])
async def test_drive_create_body_unauthenticated_audits_partial_and_marks_reauth_required(
    tmp_path: Path,
    colliding_inputs: bool,
) -> None:
    """112.a.4 A9(e): a Step 2 401 keeps the known document, audits PARTIAL and marks reauth_required."""
    drive: LocalDriveServer = LocalDriveServer(failures={"body": 401})
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        connection, _credential = await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        try:
            await service.set_policy(
                connector_id="google_drive_docs",
                action_id="google_docs_create_document",
                mode=ActionPolicyMode.ALLOW,
            )
            tools = await drive_tools(service=service, gate_holder=ConfirmationGateHolder())
            message: ToolMessage = await invoke_tool(
                tool=tools["google_docs_create_document"],
                tool_call_id="body-401",
                arguments=(
                    {**_CREATE_ARGUMENTS, "title": _DOCUMENT_ID, "initial_text": "revision-1"}
                    if colliding_inputs
                    else _CREATE_ARGUMENTS
                ),
            )
            stored, _stored_credential, _bindings = await repository.find_by_provider_full(
                provider_key="google"
            )
        finally:
            await service.close()

    assert [(call.method, call.path) for call in drive.calls] == [
        ("POST", "/v1/documents"),
        ("POST", f"/v1/documents/{_DOCUMENT_ID}:batchUpdate"),
    ]
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    assert '"document_id":"doc_1234567890"' in rows[0].summary_redacted
    assert audit_tuples(rows=rows) == [("google_docs_create_document", "allowed", "partial")]
    assert stored is not None and stored.status is ConnectorStatus.REAUTH_REQUIRED
    assert stored.security_version == connection.security_version + 1
    assert message.status == "error"
    assert '"error_type":"ConnectorReauthRequiredAfterPartialWriteError"' in str(message.content)
    assert '"document_id":"doc_1234567890"' in str(message.content)


async def test_drive_revision_conflict_is_audited_failed_not_uncertain(tmp_path: Path) -> None:
    """112.a.2 §5.4 'other ConnectorError -> failed': a rejected stale-revision edit applied nothing."""
    drive: LocalDriveServer = LocalDriveServer(failures={"edit": 400})
    async with TestServer(drive.application()) as server:
        adapter = RecordingDriveAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=DRIVE_DEFAULT_SCOPES,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        try:
            await service.set_policy(
                connector_id="google_drive_docs",
                action_id="google_docs_edit_document",
                mode=ActionPolicyMode.ALLOW,
            )
            tools = await drive_tools(service=service, gate_holder=ConfirmationGateHolder())
            message: ToolMessage = await invoke_tool(
                tool=tools["google_docs_edit_document"],
                tool_call_id="edit-conflict",
                arguments=_EDIT_ARGUMENTS,
            )
        finally:
            await service.close()

    assert message.status == "error" and len(drive.writes) == 1
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    assert "revision_conflict" in rows[0].summary_redacted
    assert audit_tuples(rows=rows) == [("google_docs_edit_document", "allowed", "failed")]
    assert (
        '"error_type":"GoogleDocsRevisionConflictError","error_code":"revision_conflict",'
        '"outcome_uncertain":false' in str(message.content)
    )
