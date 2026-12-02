"""Remaining Drive acceptance decisions through real local HTTP and public adapters."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
from src.connectors.adapters.google_drive_docs.dao import GoogleDriveReadFileRequestDAO
from src.connectors.adapters.google_drive_docs.document_parser import GoogleDocsContentExtractor
from src.connectors.dao import AdapterPreparedActionDAO, PreparedActionDAO, canonical_json_bytes
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorStaleAuthorizationError,
)
from tests.connectors.adapters.google_drive_docs._stub_google import build_service, drive_context, finalize


def tabbed_document() -> dict[str, object]:
    """Supply two distinct tabs with live emoji coordinates, bullets and a table."""
    return {
        "title": "Tabs",
        "revisionId": "r1",
        "tabs": [
            {
                "tabProperties": {"tabId": "t.0", "title": "Unread", "index": 0},
                "documentTab": {
                    "body": {
                        "content": [
                            {
                                "startIndex": 1,
                                "endIndex": 8,
                                "paragraph": {"elements": [{"textRun": {"content": "Unread\n"}}]},
                            }
                        ]
                    }
                },
            },
            {
                "tabProperties": {"tabId": "t.1", "title": "Selected", "index": 1},
                "documentTab": {
                    "body": {
                        "content": [
                            {
                                "startIndex": 1,
                                "endIndex": 7,
                                "paragraph": {
                                    "paragraphStyle": {"namedStyleType": "HEADING_1"},
                                    "elements": [
                                        {"textRun": {"content": "Hi😀\n"}},
                                        {"footnoteReference": {}},
                                    ],
                                },
                            },
                            {
                                "startIndex": 7,
                                "endIndex": 15,
                                "paragraph": {
                                    "bullet": {},
                                    "elements": [
                                        {
                                            "suggestedDeletionIds": ["delete"],
                                            "textRun": {"content": "keep\n"},
                                        },
                                        {"textRun": {"content": "new", "suggestedInsertionIds": ["insert"]}},
                                    ],
                                },
                            },
                            {
                                "startIndex": 15,
                                "endIndex": 30,
                                "table": {
                                    "tableRows": [
                                        {
                                            "tableCells": [
                                                {
                                                    "content": [
                                                        {
                                                            "paragraph": {
                                                                "elements": [
                                                                    {"textRun": {"content": "left\n"}}
                                                                ]
                                                            }
                                                        }
                                                    ]
                                                },
                                                {
                                                    "content": [
                                                        {
                                                            "paragraph": {
                                                                "elements": [
                                                                    {"textRun": {"content": "right\n"}}
                                                                ]
                                                            }
                                                        }
                                                    ]
                                                },
                                            ]
                                        }
                                    ]
                                },
                            },
                        ]
                    }
                },
            },
        ],
    }


def test_tables_bullets_deletion_suggestions_keep_live_coordinates() -> None:
    """Render deletion suggestions, hide insertions and retain raw table/bullet anchors."""
    extracted = GoogleDocsContentExtractor.extract(document_json=tabbed_document(), tab_id="t.1")
    assert extracted.content == "# Hi😀\n- keep\nleft | right\n"
    assert extracted.has_pending_suggestions
    assert extracted.omitted_element_types == ("footnoteReference",)
    assert [
        (block.block_kind, block.start_index, block.end_index, block.tab_id)
        for block in extracted.structural_blocks
    ] == [("paragraph", 1, 7, "t.1"), ("paragraph", 7, 15, "t.1"), ("table", 15, 30, "t.1")]
    assert extracted.body_end_index == 30
    assert not GoogleDocsContentExtractor.extract(document_json=tabbed_document()).has_pending_suggestions


@pytest.mark.parametrize("oversized", [False, True])
async def test_metadata_precheck_and_markdown_export(*, oversized: bool) -> None:
    """Known oversized media never downloads; Markdown reaches the export query exactly."""
    calls: list[dict[str, str]] = []

    async def google(request: web.Request) -> web.Response:
        """Record media/export admission at the Google boundary."""
        calls.append(dict(request.query))
        if request.path.endswith("/export"):
            return web.Response(body="# é😀\n".encode())
        return web.json_response(
            {
                "id": "file_1234567890",
                "name": "note",
                "size": "999",
                "mimeType": "text/plain" if oversized else "application/vnd.google-apps.document",
            }
        )

    application = web.Application()
    application.router.add_get("/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(drive_base_url=str(server.make_url("/")))
        try:
            request = GoogleDriveReadFileRequestDAO(
                file_id="file_1234567890", export_format="text/markdown", max_bytes=100, max_chars=4
            )
            if oversized:
                with pytest.raises(ConnectorConfigError, match="file_too_large"):
                    await client.read_file(access_token="token", request=request, granted_scopes=())
                assert len(calls) == 1
            else:
                result = await client.read_file(access_token="token", request=request, granted_scopes=())
                assert calls[-1] == {"mimeType": "text/markdown"}
                assert result.content_format == "text/markdown"
                assert (result.content, result.bytes_read, result.total_chars, result.truncated) == (
                    "# é😀",
                    9,
                    5,
                    True,
                )
        finally:
            await client.close()


@pytest.mark.parametrize("all_tabs", [False, True])
async def test_multitab_read_to_all_edit_operations(*, all_tabs: bool) -> None:
    """Read the second tab, then send exact live indices or explicit replacement-only all-tabs."""
    batches: list[dict[str, object]] = []
    reads: list[dict[str, str]] = []

    async def google(request: web.Request) -> web.Response:
        """Expose tab content and record ordered guarded updates."""
        if request.method == "GET":
            reads.append(dict(request.query))
            return web.json_response(tabbed_document())
        batches.append(await request.json())
        return web.json_response(
            {
                "writeControl": {"requiredRevisionId": "r2"},
                "replies": [
                    {"replaceAllText": {"occurrencesChanged": 2}},
                    {"replaceAllText": {"occurrencesChanged": 3}},
                ],
            }
        )

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(docs_base_url=str(server.make_url("/")))
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        try:
            read = await adapter.execute(
                context=drive_context(),
                action_id="google_docs_read_document",
                arguments={"document_id": "doc_1234567890", "tab_id": "t.1"},
            )
            assert read.data["active_tab_id"] == "t.1" and "Unread" not in str(read.data["content"])
            assert read.data["bytes_read"] == len(json.dumps(tabbed_document()).encode())
            assert reads == [
                {"includeTabsContent": "true", "suggestionsViewMode": "DEFAULT_FOR_CURRENT_ACCESS"}
            ]
            blocks = read.data["structural_blocks"]
            assert isinstance(blocks, list) and isinstance(blocks[1], dict)
            live_index: int = blocks[1]["start_index"]
            operations: list[dict[str, object]] = [
                {"op": "replace_all_text", "find_text": "keep", "replace_text": "kept", "match_case": False}
            ]
            if not all_tabs:
                operations += [
                    {"op": "append_text", "text": "end"},
                    {"op": "insert_text_at_index", "index": live_index, "text": "😀"},
                    {
                        "op": "delete_content_range",
                        "start_index": live_index + 2,
                        "end_index": live_index + 3,
                    },
                ]
            prepared = await adapter.prepare_action(
                context=drive_context(),
                action_id="google_docs_edit_document",
                arguments={
                    "document_id": "doc_1234567890",
                    "expected_revision_id": read.data["revision_id"],
                    "tab_id": None if all_tabs else read.data["active_tab_id"],
                    "replace_all_tabs": all_tabs,
                    "operations": operations,
                },
            )
            assert batches == []
            result = await adapter.execute(
                context=drive_context(),
                action_id="google_docs_edit_document",
                prepared_action=finalize(prepared=prepared),
            )
            assert result.data["target_tab_scope"] == ("all_tabs" if all_tabs else "t.1")
            assert result.data["applied_operation_count"] == len(operations)
            assert result.data["occurrences_replaced"] == 5
            replacement: dict[str, object] = {
                "containsText": {"text": "keep", "matchCase": False},
                "replaceText": "kept",
            }
            expected: list[dict[str, object]] = []
            if not all_tabs:
                replacement["tabsCriteria"] = {"tabIds": ["t.1"]}
            expected.append({"replaceAllText": replacement})
            if not all_tabs:
                expected += [
                    {
                        "insertText": {
                            "endOfSegmentLocation": {"segmentId": "", "tabId": "t.1"},
                            "text": "end",
                        }
                    },
                    {"insertText": {"location": {"index": 7, "tabId": "t.1"}, "text": "😀"}},
                    {"deleteContentRange": {"range": {"startIndex": 9, "endIndex": 10, "tabId": "t.1"}}},
                ]
            else:
                assert "ALL TABS" in str(prepared.confirmation_preview)
            assert batches == [{"requests": expected, "writeControl": {"requiredRevisionId": "r1"}}]
        finally:
            await adapter.close()
            await client.close()


@pytest.mark.parametrize("failure_step", ["body", "parents", "move"])
@pytest.mark.parametrize("failure_kind", ["unauthenticated", "malformed", "drop", "server_error"])
async def test_post_create_failure_retains_ids_and_stops(*, failure_step: str, failure_kind: str) -> None:
    """Each post-create HTTP failure stops at that step without retry or compensation."""
    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Fail one selected HTTP operation after acknowledging the new document."""
        step = (
            "create"
            if request.path == "/documents"
            else (
                "body"
                if request.path.endswith(":batchUpdate")
                else ("parents" if request.method == "GET" else "move")
            )
        )
        calls.append(step)
        if step == failure_step:
            if failure_kind == "drop":
                assert request.transport is not None
                request.transport.close()
                return web.Response()
            if failure_kind == "malformed":
                return web.Response(text="not-json")
            return web.json_response(
                {"error": {"status": "UNAUTHENTICATED"}},
                status=401 if failure_kind == "unauthenticated" else 500,
            )
        if step == "create":
            return web.json_response({"documentId": "doc_1234567890", "revisionId": "r1"})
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
        try:
            prepared = finalize(
                prepared=await adapter.prepare_action(
                    context=drive_context(),
                    action_id="google_docs_create_document",
                    arguments={"title": "New", "initial_text": "body", "folder_id": "folder_1234567"},
                )
            )
            expected_ids = {
                "document_id": "doc_1234567890",
                "last_known_revision_id": "r1" if failure_step == "body" else "r2",
            }
            if failure_kind == "unauthenticated":
                with pytest.raises(ConnectorReauthRequiredError) as failure:
                    await adapter.execute(
                        context=drive_context(),
                        action_id="google_docs_create_document",
                        prepared_action=prepared,
                    )
                assert getattr(failure.value, "reconciliation_ids") == expected_ids
            else:
                result = await adapter.execute(
                    context=drive_context(), action_id="google_docs_create_document", prepared_action=prepared
                )
                expected_outcome = "partial" if failure_step == "parents" else "uncertain"
                assert result.write_outcome == result.to_audit_outcome().value == expected_outcome
                assert result.reconciliation_ids == expected_ids
                assert (
                    result.data["detail_outcome"]
                    == {
                        "body": "uncertain_body_write",
                        "parents": "partial_folder_move_parents_read_failed",
                        "move": "uncertain_folder_move",
                    }[failure_step]
                )
            assert (
                calls
                == ["create", "body", "parents", "move"][: {"body": 2, "parents": 3, "move": 4}[failure_step]]
            )
        finally:
            await adapter.close()
            await client.close()


@pytest.mark.parametrize(
    "invalid", ["missing", "both", "action", "connector", "digest", "steps", "wire", "target", "body"]
)
async def test_direct_create_rejects_invalid_frozen_plan_before_http(*, invalid: str) -> None:
    """Reject dispatch ambiguity, identity mismatch and malformed rehashed plans before creation."""
    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Record any forbidden network dispatch."""
        calls.append(request.path)
        return web.json_response({"documentId": "doc_1234567890"})

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(docs_base_url=str(server.make_url("/")))
        adapter = GoogleDriveDocsConnectorAdapter(api_client=client)
        try:
            prepared = await adapter.prepare_action(
                context=drive_context(),
                action_id="google_docs_create_document",
                arguments={"title": "New", "initial_text": "body"},
            )
            changes: dict[str, object] = {}
            if invalid in ("action", "connector"):
                changes[f"{invalid}_id"] = "google_docs_edit_document" if invalid == "action" else "gmail"
            if invalid == "wire":
                changes["wire_plan_json"] = "{}"
            if invalid in ("steps", "target", "body"):
                steps = (
                    prepared.wire_plan_steps[::-1]
                    if invalid == "steps"
                    else (
                        prepared.wire_plan_steps[0].model_copy(
                            update=(
                                {"target_template": str(server.make_url("/wrong"))}
                                if invalid == "target"
                                else {"body_json": '{"title":"Changed"}'}
                            )
                        ),
                        *prepared.wire_plan_steps[1:],
                    )
                )
                changes["wire_plan_steps"] = steps
                changes["wire_plan_json"] = canonical_json_bytes(
                    value={"plan_version": 1, "steps": [step.model_dump(mode="json") for step in steps]}
                ).decode()
            frozen: PreparedActionDAO | None = finalize(prepared=prepared.model_copy(update=changes))
            if invalid == "digest":
                assert frozen is not None
                frozen = frozen.model_copy(update={"wire_plan_json": "{}"})
            if invalid == "missing":
                frozen = None
            with pytest.raises(
                ConnectorStaleAuthorizationError if invalid == "digest" else ConnectorConfigError
            ):
                await adapter.execute(
                    context=drive_context(),
                    action_id="google_docs_create_document",
                    arguments={"title": "Other"} if invalid in ("both", "missing") else None,
                    prepared_action=frozen,
                )
            assert calls == []
        finally:
            await adapter.close()
            await client.close()


@pytest.mark.parametrize("invalid_grant", [False, True])
async def test_drive_stale_refresh_publication_skip_and_invalid_grant(
    tmp_path: Path, *, invalid_grant: bool
) -> None:
    """Refresh through Drive and the real SQLite publisher, preserving sibling binding and versions."""
    from datetime import datetime, timedelta, timezone
    from src.connectors.adapters.google_auth import GoogleAuthHelper, GoogleAuthClientConfigDAO
    from src.connectors.auth.refresher import ConnectorTokenRefresher
    from src.connectors.locks import ConnectorLockManager
    from src.connectors.repository import ConnectorMetadataRepository
    from tests.connectors.test_gmail_journey import LocalGoogleProviderRegistry

    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Accept only token refresh, never Drive or Docs traffic."""
        calls.append(request.path)
        assert request.path == "/token"
        assert (await request.post())["grant_type"] == "refresh_token"
        if invalid_grant:
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response({"access_token": "fresh-drive-token", "expires_in": 3600})

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=str(server.make_url("/")).rstrip("/")),
            config=GoogleAuthClientConfigDAO(token_url_override=str(server.make_url("/token"))),
        )
        adapter = GoogleDriveDocsConnectorAdapter(google_auth_helper=helper)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        await repository.open()
        context = drive_context()
        connection = context.connection.model_copy(
            update={"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}
        )
        try:
            await repository.commit_connection_atomic(
                connection=connection,
                credential=context.credential,
                binding=context.binding,
                expected_connection_id=None,
                expected_security_version=None,
                expected_credential_version=None,
            )
            refresher = ConnectorTokenRefresher(
                repository=repository,
                lock_manager=ConnectorLockManager(locks_dir=repository.connectors_dir / "locks"),
            )
            if invalid_grant:
                with pytest.raises(ConnectorReauthRequiredError):
                    await refresher.refresh_if_stale(
                        connection_id=connection.connection_id, binding=context.binding, adapter=adapter
                    )
            else:
                refreshed_credential = await refresher.refresh_if_stale(
                    connection_id=connection.connection_id, binding=context.binding, adapter=adapter
                )
                assert (
                    await refresher.refresh_if_stale(
                        connection_id=connection.connection_id, binding=context.binding, adapter=adapter
                    )
                    == refreshed_credential
                )
            stored, credential, bindings = await repository.find_by_provider_full(provider_key="google")
            assert stored is not None and credential is not None
            assert bindings == (context.binding,)
            assert credential.refresh_token == context.credential.refresh_token
            assert stored.security_version == connection.security_version + int(invalid_grant)
            assert (
                stored.credential_version
                == credential.credential_version
                == connection.credential_version + int(not invalid_grant)
            )
            assert stored.status.value == ("reauth_required" if invalid_grant else "connected")
            if not invalid_grant:
                assert stored.expires_at is not None and stored.expires_at > datetime.now(
                    timezone.utc
                ) + timedelta(minutes=50)
            else:
                assert credential == context.credential
            assert calls == ["/token"]
        finally:
            await repository.close()
            await adapter.close()
            await helper.close()


async def test_default_adapter_closes_both_owned_http_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default construction creates real pools lazily and closes both after API/auth use."""
    import httpx
    from typing import Any

    pools: list[httpx.AsyncClient] = []

    async def google(request: web.Request) -> web.Response:
        """Serve only local synthetic Google API and refresh responses."""
        if request.method == "POST":
            return web.json_response({"access_token": "fresh-owned-token", "expires_in": 3600})
        return web.json_response({"files": []})

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:

        class LocalGoogleHTTPClient(httpx.AsyncClient):
            """Redirect the third-party HTTP boundary, retaining real pool lifecycle."""

            def __init__(self, **kwargs: Any) -> None:
                """Record allocated vendor pools without replacing adapter collaborators."""
                super().__init__(**kwargs)
                pools.append(self)

            def stream(self, method: str, url: Any, **kwargs: Any) -> Any:
                """Redirect Drive traffic to the local stub only."""
                return super().stream(method=method, url=str(server.make_url("/files")), **kwargs)

            async def post(self, url: Any, **kwargs: Any) -> httpx.Response:
                """Redirect refresh traffic to the local stub only."""
                return await super().post(url=str(server.make_url("/token")), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", LocalGoogleHTTPClient)
        monkeypatch.setenv("SLO_GOOGLE_OAUTH_CLIENT_ID", "local-client")
        adapter = GoogleDriveDocsConnectorAdapter()
        assert pools == []
        try:
            await adapter.execute(
                context=drive_context(), action_id="google_drive_search_files", arguments={}
            )
            await adapter.refresh(context=drive_context())
            assert len(pools) == 2 and all(not pool.is_closed for pool in pools)
        finally:
            await adapter.close()
        await adapter.close()
        assert all(pool.is_closed for pool in pools)


@pytest.mark.parametrize("operation", ["insert_text_at_index", "delete_content_range"])
async def test_all_tabs_rejects_mixed_edit_before_http(*, operation: str) -> None:
    """All-tab permission never widens index edits alongside replacement operations."""
    adapter = GoogleDriveDocsConnectorAdapter()
    indexed: dict[str, object] = (
        {"op": operation, "index": 1, "text": "x"}
        if operation == "insert_text_at_index"
        else {"op": operation, "start_index": 1, "end_index": 2}
    )
    try:
        with pytest.raises(ConnectorConfigError, match="invalid_drive_docs_arguments"):
            await adapter.prepare_action(
                context=drive_context(),
                action_id="google_docs_edit_document",
                arguments={
                    "document_id": "doc_1234567890",
                    "expected_revision_id": "r1",
                    "replace_all_tabs": True,
                    "operations": [
                        {"op": "replace_all_text", "find_text": "a", "replace_text": "b"},
                        indexed,
                    ],
                },
            )
    finally:
        await adapter.close()


@pytest.mark.parametrize("status", [400, 401, 403, 500, 200])
async def test_create_first_failure_has_no_recovery_or_later_requests(*, status: int) -> None:
    """Creation rejection or undecodable acknowledgement never dispatches body/move steps."""
    from src.connectors.errors import ConnectorError, ConnectorScopeError, ConnectorUncertainWriteError

    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Return a deterministic rejection or malformed acknowledgement."""
        calls.append(request.path)
        return web.Response(status=status, text="malformed")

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
            expected: type[ConnectorError] = {
                400: ConnectorConfigError,
                401: ConnectorReauthRequiredError,
                403: ConnectorScopeError,
            }.get(status, ConnectorUncertainWriteError)
            with pytest.raises(expected) as failure:
                await adapter.execute(
                    context=drive_context(), action_id="google_docs_create_document", prepared_action=prepared
                )
            assert getattr(failure.value, "reconciliation_ids") == {}
            assert calls == ["/documents"]
        finally:
            await adapter.close()
            await client.close()


async def test_drive_action_catalog_declares_required_scope_compatibility() -> None:
    """Declare exact defaults and scope alternatives without cumulative action requirements."""
    adapter = GoogleDriveDocsConnectorAdapter()
    try:
        assert adapter.descriptor().default_scopes == (
            "https://www.googleapis.com/auth/drive",
            "https://www.googleapis.com/auth/documents",
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
        )
        action_by_id = {action.action_id: action for action in adapter.actions()}
        assert tuple(action.action_id for action in adapter.actions()) == (
            "google_drive_search_files",
            "google_drive_read_file",
            "google_docs_read_document",
            "google_docs_create_document",
            "google_docs_edit_document",
        )
        assert {action_id: action.required_scopes for action_id, action in action_by_id.items()} == {
            "google_drive_search_files": (),
            "google_drive_read_file": (),
            "google_docs_read_document": (),
            "google_docs_create_document": (),
            "google_docs_edit_document": (),
        }
        assert action_by_id["google_drive_read_file"].accepted_scope_sets == (
            ("https://www.googleapis.com/auth/drive.readonly",),
            ("https://www.googleapis.com/auth/drive.file",),
            ("https://www.googleapis.com/auth/drive",),
        )
        assert action_by_id["google_drive_search_files"].accepted_scope_sets == (
            ("https://www.googleapis.com/auth/drive.readonly",),
            ("https://www.googleapis.com/auth/drive.file",),
            ("https://www.googleapis.com/auth/drive",),
        )
        assert action_by_id["google_docs_create_document"].accepted_scope_sets == (
            ("https://www.googleapis.com/auth/drive.file",),
            ("https://www.googleapis.com/auth/documents",),
            ("https://www.googleapis.com/auth/drive",),
        )
        assert action_by_id["google_docs_edit_document"].accepted_scope_sets == (
            ("https://www.googleapis.com/auth/documents",),
            ("https://www.googleapis.com/auth/drive.file",),
            ("https://www.googleapis.com/auth/drive",),
        )
        assert action_by_id["google_docs_read_document"].accepted_scope_sets == (
            ("https://www.googleapis.com/auth/drive.readonly",),
            ("https://www.googleapis.com/auth/documents.readonly",),
            ("https://www.googleapis.com/auth/documents",),
            ("https://www.googleapis.com/auth/drive.file",),
            ("https://www.googleapis.com/auth/drive",),
        )
    finally:
        await adapter.close()


async def test_borrowed_auth_helper_remains_usable_after_adapter_close() -> None:
    """Closing Drive must not retire its injected shared Google authentication owner."""
    from src.connectors.adapters.google_auth import GoogleAuthHelper, GoogleAuthClientConfigDAO
    from tests.connectors.test_gmail_journey import LocalGoogleProviderRegistry

    async def token(request: web.Request) -> web.Response:
        """Serve refresh through the helper's real owned HTTP pool."""
        return web.json_response({"access_token": "borrowed-fresh-token", "expires_in": 3600})

    application = web.Application()
    application.router.add_post("/token", token)
    async with TestServer(application) as server:
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=str(server.make_url("/")).rstrip("/")),
            config=GoogleAuthClientConfigDAO(token_url_override=str(server.make_url("/token"))),
        )
        adapter = GoogleDriveDocsConnectorAdapter(google_auth_helper=helper)
        try:
            await adapter.refresh(context=drive_context())
            await adapter.close()
            assert (
                await helper.refresh(context=drive_context())
            ).credential.access_token == "borrowed-fresh-token"
        finally:
            await adapter.close()
            await helper.close()


async def test_factory_executor_service_and_sqlite_admit_read_and_deny_reduced_google_grant(
    tmp_path: Path,
) -> None:
    """Bind real Drive schemas, execute READ+ALLOW and deny scope before any edit I/O."""
    import sqlite3
    from datetime import datetime, timezone

    from langchain_core.messages import ToolMessage
    from pydantic import ValidationError
    from langchain_core.tools import BaseTool

    from src.agents.slo_agent.tool_execution.dao import (
        ToolCallEnvelopeDAO,
        ToolConcurrencyClass,
        ToolExecutionPlanDAO,
    )
    from src.agents.slo_agent.tool_execution.executors import SequentialToolExecutor
    from src.connectors.adapters.google_drive_docs.dao import SCOPE_DRIVE_READONLY
    from src.connectors.dao import ConnectorBindingDAO
    from src.connectors.permissions.confirmation import ConfirmationGateHolder
    from src.connectors.repository import ConnectorMetadataRepository
    from src.connectors.service import ConnectorActionRequestDAO
    from src.connectors.tools.factory import ConnectorToolFactory

    provider_calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Answer one search and record any forbidden mutation dispatch."""
        provider_calls.append(f"{request.method} {request.path}")
        if request.path == "/files":
            return web.json_response(
                {"files": [{"id": "file_1234567890", "name": "Notes", "mimeType": "text/plain"}]}
            )
        return web.json_response({"writeControl": {"requiredRevisionId": "should-not-run"}})

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        api_client = GoogleDriveDocsAPIClient(drive_base_url=str(server.make_url("/")))
        adapter = GoogleDriveDocsConnectorAdapter(api_client=api_client)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        context = drive_context(scopes=(SCOPE_DRIVE_READONLY,))
        drive_binding = context.binding.model_copy(update={"cached_actions": adapter.actions()})
        service = build_service(repository=repository, adapter=adapter)
        await repository.open()
        try:
            await repository.commit_connection_atomic(
                connection=context.connection,
                credential=context.credential,
                binding=drive_binding,
                expected_connection_id=None,
                expected_security_version=None,
                expected_credential_version=None,
            )
            sibling_binding = ConnectorBindingDAO(
                connector_id="gmail",
                connection_id=context.connection.connection_id,
                transport_mode=context.binding.transport_mode,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            await repository.upsert_binding_only(
                binding=sibling_binding,
                expected_connection_security_version=context.connection.security_version,
            )
            tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
                service=service,
                gate_holder=ConfirmationGateHolder(),
            )
            tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in tools}
            assert set(tools_by_name) == {
                "google_drive_search_files",
                "google_drive_read_file",
                "google_docs_read_document",
                "google_docs_create_document",
                "google_docs_edit_document",
            }
            edit_schema = tools_by_name["google_docs_edit_document"].args_schema
            assert isinstance(edit_schema, type)
            edit_schema.model_validate(
                {
                    "document_id": "doc_1234567890",
                    "expected_revision_id": "revision-1",
                    "operations": [{"op": "append_text", "text": "safe"}],
                }
            )
            schema_invalid_edits: tuple[dict[str, object], ...] = (
                {
                    "document_id": "doc_1234567890",
                    "expected_revision_id": "revision-1",
                    "operations": [{"op": "unknown", "text": "x"}],
                },
                {
                    "document_id": "doc_1234567890",
                    "expected_revision_id": "revision-1",
                    "operations": [{"op": "append_text", "text": "x", "extra": True}],
                },
            )
            for invalid_edit in schema_invalid_edits:
                with pytest.raises(ValidationError):
                    edit_schema.model_validate(invalid_edit)

            executor = SequentialToolExecutor(tools_by_name=tools_by_name)
            schema_arguments: dict[str, dict[str, object]] = {
                "google_drive_search_files": {},
                "google_drive_read_file": {"file_id": "file_1234567890"},
                "google_docs_read_document": {"document_id": "doc_1234567890"},
                "google_docs_create_document": {"title": "New"},
                "google_docs_edit_document": {
                    "document_id": "doc_1234567890",
                    "expected_revision_id": "revision-1",
                    "operations": [{"op": "append_text", "text": "safe"}],
                },
            }
            for tool_name, arguments in schema_arguments.items():
                schema = tools_by_name[tool_name].args_schema
                assert isinstance(schema, type)
                with pytest.raises(ValidationError):
                    schema.model_validate({**arguments, "unexpected": True})
            with pytest.raises(ValidationError):
                edit_schema.model_validate(
                    {
                        "document_id": "doc_1234567890",
                        "expected_revision_id": "revision-1",
                        "operations": [{"op": "unknown", "text": "x"}],
                    }
                )

            read_messages: list[ToolMessage] = await executor.execute(
                plan=ToolExecutionPlanDAO(
                    run_concurrently=False,
                    calls=[
                        ToolCallEnvelopeDAO(
                            source_index=0,
                            call={
                                "id": "drive-read-allow",
                                "name": "google_drive_search_files",
                                "args": {"name_contains": "Notes"},
                            },
                            concurrency_class=ToolConcurrencyClass.READ_ONLY,
                        )
                    ],
                )
            )
            assert read_messages[0].status == "success"
            assert "Notes" in str(read_messages[0].content)

            edit_messages: list[ToolMessage] = await executor.execute(
                plan=ToolExecutionPlanDAO(
                    run_concurrently=False,
                    calls=[
                        ToolCallEnvelopeDAO(
                            source_index=0,
                            call={
                                "id": "drive-edit-reduced-scope",
                                "name": "google_docs_edit_document",
                                "args": {
                                    "document_id": "doc_1234567890",
                                    "expected_revision_id": "revision-1",
                                    "operations": [{"op": "append_text", "text": "forbidden"}],
                                },
                            },
                            concurrency_class=ToolConcurrencyClass.MUTATING,
                        )
                    ],
                )
            )
            assert edit_messages[0].status == "error"
            assert provider_calls == ["GET /files"]
            with sqlite3.connect(repository.db_path) as database:
                audit_rows: list[tuple[str, str, str]] = database.execute(
                    "SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid"
                ).fetchall()
            assert audit_rows == [
                ("google_drive_search_files", "allowed", "succeeded"),
                ("google_docs_edit_document", "denied_scope", "blocked"),
            ]
        finally:
            await service.close()
            await adapter.close()


async def test_tool_message_and_sqlite_audit_retain_partial_create_recovery_handle(tmp_path: Path) -> None:
    """Propagate a known document ID through the real tool service after body rejection."""
    import json
    import sqlite3
    from datetime import datetime, timezone

    from langchain_core.messages import ToolMessage
    from langchain_core.tools import BaseTool

    from src.agents.slo_agent.tool_execution.dao import (
        ToolCallEnvelopeDAO,
        ToolConcurrencyClass,
        ToolExecutionPlanDAO,
    )
    from src.agents.slo_agent.tool_execution.executors import SequentialToolExecutor
    from src.connectors.adapters.google_drive_docs.dao import SCOPE_DOCS_FULL, SCOPE_DRIVE_FILE
    from src.connectors.dao import ActionPolicyMode
    from src.connectors.permissions.confirmation import ConfirmationGateHolder
    from src.connectors.repository import ConnectorMetadataRepository
    from src.connectors.tools.factory import ConnectorToolFactory
    from tests.connectors.test_google_auth import build_google_context

    calls: list[str] = []

    async def google(request: web.Request) -> web.Response:
        """Acknowledge creation, then reject the single initial-body write."""
        calls.append(f"{request.method} {request.path}")
        if request.path == "/documents":
            return web.json_response({"documentId": "doc_1234567890", "revisionId": "revision-1"})
        return web.json_response({"error": "body rejected"}, status=400)

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        context = build_google_context()
        context = context.model_copy(
            update={
                "connection": context.connection.model_copy(
                    update={"granted_scopes": (SCOPE_DRIVE_FILE, SCOPE_DOCS_FULL)}
                ),
                "binding": context.binding.model_copy(
                    update={
                        "connector_id": "google_drive_docs",
                        "cached_actions": GoogleDriveDocsConnectorAdapter().actions(),
                    }
                ),
            }
        )
        api_client = GoogleDriveDocsAPIClient(docs_base_url=str(server.make_url("/")))
        adapter = GoogleDriveDocsConnectorAdapter(api_client=api_client)
        repository = ConnectorMetadataRepository(connectors_dir=tmp_path / "connectors")
        await repository.open()
        service = build_service(repository=repository, adapter=adapter)
        await repository.commit_connection_atomic(
            connection=context.connection,
            credential=context.credential,
            binding=context.binding,
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        await service.set_policy(
            connector_id="google_drive_docs",
            action_id="google_docs_create_document",
            mode=ActionPolicyMode.ALLOW,
        )
        try:
            create_tool: BaseTool = next(
                tool
                for tool in ConnectorToolFactory.build_active_tools(
                    service=service,
                    gate_holder=ConfirmationGateHolder(),
                )
                if tool.name == "google_docs_create_document"
            )
            messages: list[ToolMessage] = await SequentialToolExecutor(
                tools_by_name={create_tool.name: create_tool}
            ).execute(
                plan=ToolExecutionPlanDAO(
                    run_concurrently=False,
                    calls=[
                        ToolCallEnvelopeDAO(
                            source_index=0,
                            call={
                                "id": "drive-partial-create",
                                "name": create_tool.name,
                                "args": {"title": "Known document", "initial_text": "body"},
                            },
                            concurrency_class=ToolConcurrencyClass.MUTATING,
                        )
                    ],
                )
            )
            assert messages[0].status == "success"
            message_result: dict[str, object] = json.loads(str(messages[0].content))
            assert message_result["write_outcome"] == "partial"
            assert message_result["reconciliation_ids"] == {
                "document_id": "doc_1234567890",
                "last_known_revision_id": "revision-1",
            }
            assert calls == [
                "POST /documents",
                "POST /documents/doc_1234567890:batchUpdate",
            ]
            with sqlite3.connect(repository.db_path) as database:
                audit = database.execute(
                    "SELECT decision, outcome, summary_redacted FROM action_audit_log "
                    "WHERE action_id = 'google_docs_create_document'"
                ).fetchone()
            assert audit is not None
            assert audit[:2] == ("allowed", "partial")
            assert '"document_id":"doc_1234567890"' in audit[2]
            assert '"last_known_revision_id":"revision-1"' in audit[2]
        finally:
            await service.close()
            await adapter.close()


@pytest.mark.parametrize("approve", [False, True])
async def test_slo_tui_confirms_every_drive_read_action_using_full_preview_and_real_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, approve: bool
) -> None:
    """Approve or deny all three READ+CONFIRM tools through SloTUI, factory, service and SQLite."""
    from src.connectors.dao import ActionPolicyMode
    from tests.connectors.adapters.google_drive_docs._google_pilot import (
        build_google_service,
        missing_painted_text,
        read_audit_rows,
        run_google_tui,
        scripted_tool_turns,
        seed_google_connection,
    )

    provider_calls: list[tuple[str, str, dict[str, str]]] = []
    document = {
        "documentId": "doc_1234567890",
        "title": "Tab-aware document",
        "revisionId": "viewer-revision",
        "tabs": [
            {
                "tabProperties": {"tabId": "tab-main", "title": "Main", "index": 0},
                "documentTab": {
                    "body": {
                        "content": [
                            {
                                "startIndex": 1,
                                "endIndex": 7,
                                "paragraph": {"elements": [{"textRun": {"content": "main text\n"}}]},
                            }
                        ]
                    }
                },
            },
            {
                "tabProperties": {"tabId": "tab-second", "title": "Second", "index": 1},
                "documentTab": {
                    "body": {
                        "content": [
                            {
                                "startIndex": 1,
                                "endIndex": 9,
                                "paragraph": {"elements": [{"textRun": {"content": "second\n"}}]},
                            }
                        ]
                    }
                },
            },
        ],
    }

    async def google(request: web.Request) -> web.Response:
        """Serve each read action at its real third-party HTTP boundary."""
        provider_calls.append((request.method, request.path, dict(request.query)))
        if request.path.endswith("/drive/v3/files"):
            return web.json_response({"files": []})
        if request.path == "/drive/v3/files/file_1234567890":
            if request.query.get("alt") == "media":
                return web.Response(text="Text file body")
            return web.json_response(
                {"id": "file_1234567890", "name": "Notes file", "mimeType": "text/plain", "size": "15"}
            )
        if request.path == "/v1/documents/doc_1234567890":
            return web.json_response(document)
        raise AssertionError(f"Unexpected local Google request: {request.method} {request.path}")

    read_action_ids: tuple[str, ...] = (
        "google_drive_search_files",
        "google_drive_read_file",
        "google_docs_read_document",
    )
    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", google)
    async with TestServer(application) as server:
        base_url: str = str(server.make_url("/")).rstrip("/")
        adapter = GoogleDriveDocsConnectorAdapter(
            api_client=GoogleDriveDocsAPIClient(
                drive_base_url=f"{base_url}/drive/v3", docs_base_url=f"{base_url}/v1"
            )
        )
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"google_drive_docs": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=adapter.descriptor().default_scopes,
            cached_actions_by_connector={"google_drive_docs": adapter.actions()},
        )
        for action_id in read_action_ids:
            await service.set_policy(
                connector_id="google_drive_docs", action_id=action_id, mode=ActionPolicyMode.CONFIRM
            )
        model = scripted_tool_turns(
            calls=[
                ("google_drive_search_files", {"name_contains": "Draft"}, "drive-confirm-search"),
                (
                    "google_drive_read_file",
                    {"file_id": "file_1234567890", "max_chars": 12},
                    "drive-confirm-file",
                ),
                (
                    "google_docs_read_document",
                    {"document_id": "doc_1234567890", "tab_id": "tab-second"},
                    "drive-confirm-docs",
                ),
            ]
        )
        expected_previews: tuple[tuple[str, ...], ...] = (
            ("Search Google Drive files", "Name Contains: Draft"),
            ("Read Google Drive file file_1234567890", "File Id: file_1234567890"),
            ("Read Google Doc doc_1234567890", "Document Id: doc_1234567890", "Tab Id: tab-second"),
        )
        try:
            async with run_google_tui(
                workdir=tmp_path, service=service, model=model, size=(100, 30), monkeypatch=monkeypatch
            ) as journey:
                for preview_expectations in expected_previews:
                    await journey.submit_prompt(text="Read from Google Drive.")
                    screen = await journey.await_confirmation()
                    painted: str = await journey.painted_preview(screen=screen)
                    assert missing_painted_text(painted=painted, expected=preview_expectations) == [], painted
                    await journey.settle(screen=screen, decision="approve" if approve else "deny")
        finally:
            await service.close()

    assert [call[1] for call in provider_calls] == (
        [
            "/drive/v3/files",
            "/drive/v3/files/file_1234567890",
            "/drive/v3/files/file_1234567890",
            "/v1/documents/doc_1234567890",
        ]
        if approve
        else []
    )
    if approve:
        assert provider_calls[-1][2] == {
            "includeTabsContent": "true",
            "suggestionsViewMode": "DEFAULT_FOR_CURRENT_ACCESS",
        }
    assert [(row.action_id, row.decision, row.outcome) for row in read_audit_rows(repository=repository)] == [
        (action_id, "confirmed" if approve else "denied_user", "succeeded" if approve else "blocked")
        for action_id in read_action_ids
    ]


async def test_read_failure_explains_app_file_boundary_and_preserves_retry_after() -> None:
    """Read failures expose safe recovery guidance without reflecting provider secrets."""
    from src.connectors.adapters.google_drive_docs.dao import SCOPE_DRIVE_FILE, GoogleDriveSearchRequestDAO
    from src.connectors.errors import ConnectorTransportError

    async def google(request: web.Request) -> web.Response:
        """Return a missing app-authorized file or a throttled read."""
        return web.json_response(
            {"error": "synthetic-secret"},
            status=404 if request.path != "/files" else 429,
            headers={"Retry-After": "12"},
        )

    application = web.Application()
    application.router.add_get("/{tail:.*}", google)
    async with TestServer(application) as server:
        client = GoogleDriveDocsAPIClient(drive_base_url=str(server.make_url("/")))
        try:
            with pytest.raises(ConnectorTransportError) as missing:
                await client.read_file(
                    access_token="token",
                    request=GoogleDriveReadFileRequestDAO(file_id="file_1234567890"),
                    granted_scopes=(SCOPE_DRIVE_FILE,),
                )
            assert missing.value.error_code == "file_not_found"
            assert "app-authorized" in str(missing.value)
            with pytest.raises(ConnectorTransportError) as throttled:
                await client.search_files(
                    access_token="token",
                    request=GoogleDriveSearchRequestDAO(),
                    include_shared_drives=False,
                    granted_scopes=(),
                )
            assert getattr(throttled.value, "retry_after", None) == "12"
            assert "synthetic-secret" not in str(throttled.value)
        finally:
            await client.close()
