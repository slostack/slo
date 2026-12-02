"""Adapter/HTTP journeys; permission and tool exposure belong to deferred 112.a.2."""

from __future__ import annotations

import json
from pathlib import Path
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from src.connectors.errors import ConnectorConfigError


async def test_drive_search_escaping_corpora_pagination_incomplete_search_and_scope_note() -> None:
    """Preserve opaque empty-page continuation and truthful app-file scope boundaries."""
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.adapters.google_drive_docs.dao import GoogleDriveSearchRequestDAO, SCOPE_DRIVE_FILE

    queries: list[dict[str, str]] = []

    async def search(request: web.Request) -> web.Response:
        """Record exact queries and return a nonterminal empty page."""
        queries.append(dict(request.query))
        if request.query.get("pageToken") == "opaque+next":
            return web.json_response(
                {"files": [{"id": "file_1234567890", "name": "Second page", "mimeType": "text/plain"}]}
            )
        return web.json_response({"files": [], "nextPageToken": "opaque+next", "incompleteSearch": True})

    application = web.Application()
    application.router.add_get("/drive/files", search)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(drive_base_url=str(server.make_url("/drive")))
        try:
            for shared in (False, True):
                result = await client.search_files(
                    access_token="test-token",
                    request=GoogleDriveSearchRequestDAO(name_contains="a'\\b"),
                    include_shared_drives=shared,
                    granted_scopes=(SCOPE_DRIVE_FILE,),
                )
                assert (
                    result.next_page_token == "opaque+next" and result.incomplete_search and not result.files
                )
                assert result.access_scope_note and "no terminal Google Picker" in result.access_scope_note
            next_page = await client.search_files(
                access_token="test-token",
                request=GoogleDriveSearchRequestDAO(page_token=result.next_page_token),
                include_shared_drives=False,
                granted_scopes=(SCOPE_DRIVE_FILE,),
            )
            assert next_page.next_page_token is None
            assert [file.name for file in next_page.files] == ["Second page"]
            assert queries[-1]["pageToken"] == "opaque+next"
            assert queries[0]["q"] == "trashed = false and name contains 'a\\'\\\\b'"
            assert [query["corpora"] for query in queries] == ["user", "allDrives", "user"]
            assert (
                queries[0]["fields"]
                == "nextPageToken,incompleteSearch,files(id,name,mimeType,modifiedTime,size,webViewLink,trashed,parents)"
            )
        finally:
            await client.close()


@pytest.mark.parametrize(
    "mime",
    [
        "text/plain",
        "application/vnd.google-apps.document",
        "application/vnd.google-apps.spreadsheet",
        "application/vnd.google-apps.presentation",
        "application/pdf",
    ],
)
async def test_drive_read_streamed_byte_bounds_exports_and_mime_guards(*, mime: str) -> None:
    """Reject binary files and growing downloads; preserve Unicode char and byte accounting."""
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.adapters.google_drive_docs.dao import GoogleDriveReadFileRequestDAO

    calls: list[str] = []

    async def file(request: web.Request) -> web.Response:
        """Metadata deliberately omits size so the stream must enforce its cap."""
        calls.append(str(request.rel_url))
        if request.query.get("alt") == "media" or request.path.endswith("/export"):
            return web.Response(body="é😀hello".encode())
        return web.json_response({"id": "file_1234567890", "name": "note", "mimeType": mime})

    application = web.Application()
    application.router.add_get("/files/{tail:.*}", file)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(drive_base_url=str(server.make_url("/")))
        try:
            if mime == "application/pdf":
                with pytest.raises(ConnectorConfigError, match="unsupported_mime_type"):
                    await client.read_file(
                        access_token="token",
                        request=GoogleDriveReadFileRequestDAO(file_id="file_1234567890"),
                        granted_scopes=(),
                    )
                assert len(calls) == 1
                return
            result = await client.read_file(
                access_token="token",
                request=GoogleDriveReadFileRequestDAO(file_id="file_1234567890", max_chars=2),
                granted_scopes=(),
            )
            assert (
                result.content == "é😀"
                and result.bytes_read == 11
                and result.total_chars == 7
                and result.truncated
            )
            with pytest.raises(ConnectorConfigError, match="file_too_large"):
                await client.read_file(
                    access_token="token",
                    request=GoogleDriveReadFileRequestDAO(file_id="file_1234567890", max_bytes=3),
                    granted_scopes=(),
                )
        finally:
            await client.close()


async def test_docs_read_viewer_revision_json_bound_and_all_read_confirm_previews() -> None:
    """A viewer has no fabricated revision; raw JSON and readable text have separate caps."""
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.adapters.google_drive_docs.dao import GoogleDocsReadRequestDAO

    payload = {
        "documentId": "doc_1234567890",
        "title": "Viewer",
        "body": {"content": []},
        "padding": "x" * 2000,
    }

    async def document(request: web.Request) -> web.Response:
        """Return bounded legacy document JSON without a revision token."""
        assert request.query == {
            "includeTabsContent": "true",
            "suggestionsViewMode": "DEFAULT_FOR_CURRENT_ACCESS",
        }
        return web.json_response(payload)

    application = web.Application()
    application.router.add_get("/documents/{id}", document)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(docs_base_url=str(server.make_url("/")))
        try:
            result = await client.read_document(
                access_token="token",
                request=GoogleDocsReadRequestDAO(document_id="doc_1234567890"),
                granted_scopes=(),
            )
            assert result.revision_id is None and not result.can_edit_revision
            assert result.bytes_read == len(json.dumps(payload).encode())
            with pytest.raises(ConnectorConfigError, match="document_json_too_large"):
                await client.read_document(
                    access_token="token",
                    request=GoogleDocsReadRequestDAO(document_id="doc_1234567890", max_response_bytes=1024),
                    granted_scopes=(),
                )
        finally:
            await client.close()


async def test_create_google_doc_compound_scope_slot_substitution_move_and_preview_rules() -> None:
    """Freeze the plan, substitute only typed slots and remove the original parent."""
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.adapters.google_drive_docs.dao import SCOPE_DOCS_FULL
    from src.connectors.errors import ConnectorScopeError
    from tests.connectors.adapters.google_drive_docs._stub_google import drive_context, finalize

    calls: list[tuple[str, str, object]] = []

    async def google(request: web.Request) -> web.Response:
        """Record every step and return typed response bindings."""
        body = await request.json() if request.method == "POST" else None
        calls.append((request.method, str(request.rel_url), body))
        if request.path == "/docs/documents":
            return web.json_response({"documentId": "doc_1234567890", "revisionId": 'r"1'})
        if request.path.endswith(":batchUpdate"):
            return web.json_response({"writeControl": {"requiredRevisionId": "r2"}, "replies": [{}]})
        if request.method == "GET":
            return web.json_response({"parents": ["parent_1234567"]})
        return web.json_response({"id": "doc_1234567890", "parents": ["folder_1234567"]})

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(
            docs_base_url=str(server.make_url("/docs")), drive_base_url=str(server.make_url("/drive"))
        )
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        arguments = {
            "title": "New",
            "initial_text": "{post_create_revision_id} {created_document_id}",
            "folder_id": "folder_1234567",
        }
        try:
            with pytest.raises(ConnectorScopeError):
                await adapter.prepare_action(
                    context=drive_context(scopes=(SCOPE_DOCS_FULL,)),
                    action_id="google_docs_create_document",
                    arguments=arguments,
                )
            assert calls == []
            prepared = await adapter.prepare_action(
                context=drive_context(), action_id="google_docs_create_document", arguments=arguments
            )
            assert calls == [] and len(prepared.wire_plan_steps) == 4
            assert "inherit" in str(prepared.confirmation_preview)
            result = await adapter.execute(
                context=drive_context(),
                action_id="google_docs_create_document",
                prepared_action=finalize(prepared=prepared),
            )
            assert result.write_outcome == "succeeded"
            assert result.reconciliation_ids == {
                "document_id": "doc_1234567890",
                "last_known_revision_id": "r2",
            }
            assert calls[1][2] == {
                "requests": [{"insertText": {"location": {"index": 1}, "text": arguments["initial_text"]}}],
                "writeControl": {"requiredRevisionId": 'r"1'},
            }
            assert "removeParents=parent_1234567" in calls[3][1]
            assert "addParents=folder_1234567" in calls[3][1]
        finally:
            await adapter.close()
            await client.close()


@pytest.mark.parametrize(
    "status,expected", [(400, "partial"), (500, "uncertain"), (200, "uncertain"), (401, "reauth")]
)
async def test_create_google_doc_partial_uncertain_reauth_and_cancellation_recovery(
    *, status: int, expected: str
) -> None:
    """A body failure preserves the created handle and prevents folder operations or retry."""
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.errors import ConnectorReauthRequiredError
    from tests.connectors.adapters.google_drive_docs._stub_google import drive_context, finalize

    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Create once, then reject or return malformed body acknowledgement."""
        calls.append(request.path)
        if request.path == "/documents":
            return web.json_response({"documentId": "doc_1234567890", "revisionId": "r1"})
        return web.json_response({}, status=status)

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(docs_base_url=str(server.make_url("/")))
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        try:
            prepared = finalize(
                prepared=await adapter.prepare_action(
                    context=drive_context(),
                    action_id="google_docs_create_document",
                    arguments={"title": "New", "initial_text": "body", "folder_id": "folder_1234567"},
                )
            )
            if expected == "reauth":
                with pytest.raises(ConnectorReauthRequiredError) as failure:
                    await adapter.execute(
                        context=drive_context(),
                        action_id="google_docs_create_document",
                        prepared_action=prepared,
                    )
                assert getattr(failure.value, "reconciliation_ids")["document_id"] == "doc_1234567890"
            else:
                result = await adapter.execute(
                    context=drive_context(), action_id="google_docs_create_document", prepared_action=prepared
                )
                assert result.write_outcome == expected
                assert result.to_audit_outcome().value == expected
                assert result.reconciliation_ids["document_id"] == "doc_1234567890"
            assert calls == ["/documents", "/documents/doc_1234567890:batchUpdate"]
        finally:
            await adapter.close()
            await client.close()


@pytest.mark.parametrize(
    "status,body,error_code",
    [
        (
            200,
            {
                "writeControl": {"requiredRevisionId": "r2"},
                "replies": [{"replaceAllText": {"occurrencesChanged": 2}}],
            },
            None,
        ),
        (400, {"error": {"status": "FAILED_PRECONDITION"}}, "revision_conflict"),
        (400, {"error": {"message": "requiredRevisionId does not match"}}, "revision_conflict"),
        (400, {"error": {"details": [{"message": "REVISION mismatch"}]}}, "revision_conflict"),
        (409, {"error": {"status": "ABORTED"}}, "revision_conflict"),
        (412, {"error": {"status": "FAILED_PRECONDITION"}}, "revision_conflict"),
        (400, {"error": {"message": "invalid index"}}, "invalid_docs_request"),
        (500, {}, "uncertain_write"),
        (200, {}, "malformed_write_response"),
    ],
)
async def test_edit_google_doc_tab_guard_utf16_revision_conflict_and_uncertain_write(
    *, status: int, body: dict[str, object], error_code: str | None
) -> None:
    """Send explicit tab and revision once, retaining known IDs on failures."""
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.errors import ConnectorError
    from tests.connectors.adapters.google_drive_docs._stub_google import drive_context, finalize

    requests: list[object] = []

    async def batch(request: web.Request) -> web.Response:
        """Record the exact guarded edit body."""
        requests.append(await request.json())
        return web.json_response(body, status=status)

    application = web.Application()
    application.router.add_post("/documents/{id}:batchUpdate", batch)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(docs_base_url=str(server.make_url("/")))
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        try:
            prepared = finalize(
                prepared=await adapter.prepare_action(
                    context=drive_context(),
                    action_id="google_docs_edit_document",
                    arguments={
                        "document_id": "doc_1234567890",
                        "expected_revision_id": "r1",
                        "tab_id": "t.0",
                        "operations": [
                            {"op": "replace_all_text", "find_text": "a", "replace_text": "b"},
                            {"op": "insert_text_at_index", "index": 12, "text": "😀"},
                        ],
                    },
                )
            )
            assert requests == []
            if error_code:
                with pytest.raises(ConnectorError, match=error_code) as failure:
                    await adapter.execute(
                        context=drive_context(),
                        action_id="google_docs_edit_document",
                        prepared_action=prepared,
                    )
                assert getattr(failure.value, "reconciliation_ids") == {
                    "document_id": "doc_1234567890",
                    "last_known_revision_id": "r1",
                }
            else:
                result = await adapter.execute(
                    context=drive_context(), action_id="google_docs_edit_document", prepared_action=prepared
                )
                assert result.data["occurrences_replaced"] == 2 and result.data["target_tab_scope"] == "t.0"
                assert result.reconciliation_ids["last_known_revision_id"] == "r2"
            assert requests == [
                {
                    "requests": [
                        {
                            "replaceAllText": {
                                "containsText": {"text": "a", "matchCase": True},
                                "replaceText": "b",
                                "tabsCriteria": {"tabIds": ["t.0"]},
                            }
                        },
                        {"insertText": {"location": {"index": 12, "tabId": "t.0"}, "text": "😀"}},
                    ],
                    "writeControl": {"requiredRevisionId": "r1"},
                }
            ]
        finally:
            await adapter.close()
            await client.close()


@pytest.mark.parametrize("failure_step", ["body", "parents", "move"])
async def test_cancel_after_create_preserves_recovery_handle_without_retry(
    tmp_path: Path, *, failure_step: str
) -> None:
    """Cancellation preserves known IDs on the raised cancellation before any later effect."""
    import asyncio
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from tests.connectors.adapters.google_drive_docs._stub_google import drive_context, finalize

    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Park the chosen post-create step until cancellation is observed."""
        calls.append(request.method + request.path)
        if request.path == "/documents":
            return web.json_response({"documentId": "doc_1234567890", "revisionId": "r1"})
        step = (
            "body"
            if request.path.endswith(":batchUpdate")
            else ("parents" if request.method == "GET" else "move")
        )
        if step == failure_step:
            entered.set()
            await release.wait()
        if step == "body":
            return web.json_response({"writeControl": {"requiredRevisionId": "r2"}})
        return web.json_response({"parents": [], "id": "doc_1234567890"})

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(
            docs_base_url=str(server.make_url("/")), drive_base_url=str(server.make_url("/"))
        )
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        task = None
        try:
            prepared = finalize(
                prepared=await adapter.prepare_action(
                    context=drive_context(),
                    action_id="google_docs_create_document",
                    arguments={"title": "New", "initial_text": "body", "folder_id": "folder_1234567"},
                )
            )
            from src.connectors.dao import ActionPolicyMode
            from src.connectors.repository import ConnectorMetadataRepository
            from src.connectors.service import ConnectorActionRequestDAO
            from tests.connectors.adapters.google_drive_docs._stub_google import build_service
            import sqlite3

            context = drive_context()
            repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
            await repository.open()
            await repository.commit_connection_atomic(
                connection=context.connection,
                credential=context.credential,
                binding=context.binding.model_copy(update={"cached_actions": adapter.actions()}),
                expected_connection_id=None,
                expected_security_version=None,
                expected_credential_version=None,
            )
            service = build_service(repository=repository, adapter=adapter)
            await service.set_policy(
                connector_id="google_drive_docs",
                action_id="google_docs_create_document",
                mode=ActionPolicyMode.ALLOW,
            )
            task = asyncio.create_task(
                service.execute_action(
                    request=ConnectorActionRequestDAO(
                        tool_call_id="cancel-create",
                        connector_id="google_drive_docs",
                        action_id="google_docs_create_document",
                        arguments={"title": "New", "initial_text": "body", "folder_id": "folder_1234567"},
                    )
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
            assert getattr(cancelled.value, "reconciliation_ids")["document_id"] == "doc_1234567890"
            with sqlite3.connect(repository.db_path) as database:
                audit = database.execute("SELECT outcome, summary_redacted FROM action_audit_log").fetchone()
            assert audit is not None and audit[0] == "uncertain"
            assert '"document_id":"doc_1234567890"' in audit[1]
            assert '"last_known_revision_id":"' + ("r1" if failure_step == "body" else "r2") + '"' in audit[1]
            await service.close()
            assert len(calls) == {"body": 2, "parents": 3, "move": 4}[failure_step]
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await adapter.close()
            await client.close()


@pytest.mark.parametrize(
    "create_response,initial_text,expected",
    [
        ({"documentId": "doc_1234567890"}, None, "succeeded"),
        ({"documentId": "doc_1234567890"}, "body", "partial_missing_revision_for_body"),
        ({"documentId": "doc_1234567890", "revisionId": 42}, "body", "uncertain"),
        ({"documentId": "../hostile"}, "body", "uncertain"),
        ({"documentId": "doc_1234567890&x=1"}, "body", "uncertain"),
    ],
)
async def test_create_acknowledgement_retains_only_valid_ids(
    *, create_response: dict[str, object], initial_text: str | None, expected: str
) -> None:
    """Title-only missing revision is valid; malformed IDs never trigger later HTTP."""
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.errors import ConnectorUncertainWriteError
    from tests.connectors.adapters.google_drive_docs._stub_google import drive_context, finalize

    calls: list[str] = []

    async def create(request: web.Request) -> web.Response:
        """Return one controlled creation acknowledgement."""
        calls.append(request.path)
        return web.json_response(create_response)

    application = web.Application()
    application.router.add_post("/documents", create)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(docs_base_url=str(server.make_url("/")))
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        try:
            prepared = finalize(
                prepared=await adapter.prepare_action(
                    context=drive_context(),
                    action_id="google_docs_create_document",
                    arguments={"title": "New", "initial_text": initial_text},
                )
            )
            if expected == "uncertain":
                with pytest.raises(ConnectorUncertainWriteError) as failure:
                    await adapter.execute(
                        context=drive_context(),
                        action_id="google_docs_create_document",
                        prepared_action=prepared,
                    )
                ids = getattr(failure.value, "reconciliation_ids")
                assert ids == (
                    {"document_id": "doc_1234567890"}
                    if create_response["documentId"] == "doc_1234567890"
                    else {}
                )
            else:
                result = await adapter.execute(
                    context=drive_context(), action_id="google_docs_create_document", prepared_action=prepared
                )
                assert result.data["detail_outcome"] == expected
                assert result.reconciliation_ids == {"document_id": "doc_1234567890"}
            assert calls == ["/documents"]
        finally:
            await adapter.close()
            await client.close()


@pytest.mark.parametrize(
    "parents,status,expected,patch_count",
    [
        ([], 200, "succeeded", 1),
        (["folder_1234567"], 200, "succeeded", 0),
        (["../bad"], 200, "partial", 0),
        (["parent_1234567&x=1"], 200, "partial", 0),
        ([], 404, "partial", 1),
        ([], 500, "uncertain", 1),
    ],
)
async def test_folder_move_outcomes_and_parent_slot_validation(
    *, parents: list[str], status: int, expected: str, patch_count: int
) -> None:
    """Parent IDs are validated and no-op moves never send PATCH."""
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from tests.connectors.adapters.google_drive_docs._stub_google import drive_context, finalize

    patches: list[dict[str, str]] = []

    async def google(request: web.Request) -> web.Response:
        """Serve title-only create then controlled parent and move responses."""
        if request.method == "POST":
            return web.json_response({"documentId": "doc_1234567890"})
        if request.method == "GET":
            return web.json_response({"parents": parents})
        patches.append(dict(request.query))
        return web.json_response({"id": "doc_1234567890"}, status=status)

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(
            docs_base_url=str(server.make_url("/")), drive_base_url=str(server.make_url("/"))
        )
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        try:
            prepared = finalize(
                prepared=await adapter.prepare_action(
                    context=drive_context(),
                    action_id="google_docs_create_document",
                    arguments={"title": "New", "folder_id": "folder_1234567"},
                )
            )
            result = await adapter.execute(
                context=drive_context(), action_id="google_docs_create_document", prepared_action=prepared
            )
            assert result.write_outcome == expected and len(patches) == patch_count
            assert result.reconciliation_ids == {"document_id": "doc_1234567890"}
            assert all("removeParents" not in query for query in patches)
        finally:
            await adapter.close()
            await client.close()


async def test_schema_binding_scope_gate_redaction_bridge_exclusion_and_close_ownership() -> None:
    """Core catalog has five strict schemas; borrowed pools survive adapter/client closure.

    Tool binding, scope admission, ToolMessage redaction and bridge routing are 112.a.2.
    """
    import httpx
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from tests.connectors.adapters.google_drive_docs._stub_google import drive_context, finalize

    async def google(request: web.Request) -> web.Response:
        """Return deterministic read responses without any external traffic."""
        if request.path == "/files":
            return web.json_response({"files": []})
        if request.path.startswith("/documents/"):
            return web.json_response({"title": "Doc", "body": {"content": []}})
        if request.query.get("alt") == "media":
            return web.Response(text="text")
        return web.json_response({"id": "file_1234567890", "name": "note", "mimeType": "text/plain"})

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server, httpx.AsyncClient() as pool:
        client = GoogleDriveDocsAPIClient(
            docs_base_url=str(server.make_url("/")),
            drive_base_url=str(server.make_url("/")),
            http_client=pool,
        )
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        actions = adapter.actions()
        assert len(actions) == 5 and all(
            action.input_json_schema["additionalProperties"] is False for action in actions
        )
        for action_id, arguments in (
            ("google_drive_search_files", {}),
            ("google_drive_read_file", {"file_id": "file_1234567890"}),
            ("google_docs_read_document", {"document_id": "doc_1234567890"}),
        ):
            prepared = await adapter.prepare_action(
                context=drive_context(), action_id=action_id, arguments=arguments
            )
            assert prepared.confirmation_preview.content_sections == ()
            raw = await adapter.execute(context=drive_context(), action_id=action_id, arguments=arguments)
            confirmed = await adapter.execute(
                context=drive_context(), action_id=action_id, prepared_action=finalize(prepared=prepared)
            )
            assert raw.data == confirmed.data
        await adapter.close()
        assert (await pool.get(str(server.make_url("/files")))).status_code == 200
        await client.close()
        await client.close()
        assert not pool.is_closed
        assert (await pool.get(str(server.make_url("/files")))).status_code == 200


@pytest.mark.parametrize("target", ["body", "parents", "move", "edit"])
async def test_http_timeout_is_single_attempt_with_recovery_ids(*, target: str) -> None:
    """Local HTTP stalls yield uncertain writes but a failed parents GET is partial."""
    import asyncio
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.errors import ConnectorUncertainWriteError
    from tests.connectors.adapters.google_drive_docs._stub_google import drive_context, finalize

    release = asyncio.Event()
    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Hold the selected endpoint past the client's injected request deadline."""
        calls.append(request.method + request.path)
        if request.path == "/documents":
            return web.json_response({"documentId": "doc_1234567890", "revisionId": "r1"})
        step = (
            "body"
            if request.path.endswith(":batchUpdate")
            else ("parents" if request.method == "GET" else "move")
        )
        if target == step or target == "edit":
            await release.wait()
        return web.json_response(
            {"writeControl": {"requiredRevisionId": "r2"}, "parents": [], "id": "doc_1234567890"}
        )

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(
            docs_base_url=str(server.make_url("/")),
            drive_base_url=str(server.make_url("/")),
            timeout_seconds=0.05,
        )
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        action_id = "google_docs_edit_document" if target == "edit" else "google_docs_create_document"
        arguments = (
            {
                "document_id": "doc_1234567890",
                "expected_revision_id": "r1",
                "operations": [{"op": "append_text", "text": "a"}],
            }
            if target == "edit"
            else {"title": "New", "initial_text": "body", "folder_id": "folder_1234567"}
        )
        try:
            prepared = finalize(
                prepared=await adapter.prepare_action(
                    context=drive_context(), action_id=action_id, arguments=arguments
                )
            )
            if target == "edit":
                with pytest.raises(ConnectorUncertainWriteError) as failure:
                    await adapter.execute(
                        context=drive_context(), action_id=action_id, prepared_action=prepared
                    )
                assert getattr(failure.value, "reconciliation_ids")["document_id"] == "doc_1234567890"
            else:
                result = await adapter.execute(
                    context=drive_context(), action_id=action_id, prepared_action=prepared
                )
                assert result.write_outcome == ("partial" if target == "parents" else "uncertain")
                assert result.reconciliation_ids["document_id"] == "doc_1234567890"
            assert len(calls) == {"edit": 1, "body": 2, "parents": 3, "move": 4}[target]
        finally:
            release.set()
            await adapter.close()
            await client.close()


@pytest.mark.parametrize(
    "status,error,expected",
    [
        (403, "exportSizeLimitExceeded", "export_size_limit_exceeded"),
        (403, "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "google_scope_or_access_denied"),
        (401, "UNAUTHENTICATED", "google_unauthenticated"),
        (429, "busy", "google_api_unavailable"),
        (400, "invalidValue pageToken", "invalid_page_token"),
    ],
)
async def test_google_error_classification_never_echoes_provider_secrets(
    *, status: int, error: str, expected: str
) -> None:
    """Provider errors remain single-attempt safe codes, not raw reflected response bodies."""
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.adapters.google_drive_docs.dao import GoogleDriveSearchRequestDAO
    from src.connectors.errors import ConnectorError

    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Echo a synthetic token to prove it is not exposed by exception messages."""
        calls.append(request.path)
        return web.json_response({"error": error, "secret": "synthetic-access-token"}, status=status)

    application = web.Application()
    application.router.add_get("/files", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(drive_base_url=str(server.make_url("/")))
        try:
            with pytest.raises(ConnectorError, match=expected) as failure:
                await client.search_files(
                    access_token="synthetic-access-token",
                    request=GoogleDriveSearchRequestDAO(),
                    include_shared_drives=False,
                    granted_scopes=(),
                )
            assert "synthetic-access-token" not in str(failure.value)
            assert calls == ["/files"]
        finally:
            await client.close()


async def test_malformed_metadata_is_a_safe_transport_error() -> None:
    """Invalid provider objects cannot leak KeyError or Pydantic input contents."""
    from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
    from src.connectors.adapters.google_drive_docs.dao import GoogleDriveSearchRequestDAO
    from src.connectors.errors import ConnectorTransportError

    async def google(request: web.Request) -> web.Response:
        """Return an incomplete file summary."""
        return web.json_response({"files": [{"id": "synthetic-secret"}]})

    application = web.Application()
    application.router.add_get("/files", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(drive_base_url=str(server.make_url("/")))
        try:
            with pytest.raises(ConnectorTransportError, match="malformed_google_response"):
                await client.search_files(
                    access_token="token",
                    request=GoogleDriveSearchRequestDAO(),
                    include_shared_drives=False,
                    granted_scopes=(),
                )
        finally:
            await client.close()
