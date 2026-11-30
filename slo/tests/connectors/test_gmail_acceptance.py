"""Acceptance journeys for Gmail through registry, tools, service, HTTP and SQLite."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from aiohttp import web
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from pydantic import ValidationError
from src.agents.base import LLMBuildResult
from src.agents.providers import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.slo_agent.tool_execution.dao import (
    ToolCallEnvelopeDAO,
    ToolConcurrencyClass,
    ToolExecutionPlanDAO,
)
from src.agents.slo_agent.tool_execution.executors import SequentialToolExecutor
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_resolver import CredentialResolver
from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from src.connectors.adapters.gmail.dao import GMAIL_SCOPE_COMPOSE, GMAIL_SCOPE_READONLY, GMAIL_SCOPE_SEND
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.dao import (
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    PreparedActionDAO,
    ActionPolicyMode,
    AuthResultDAO,
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
)
from src.connectors.errors import ConnectorConfigError, ConnectorScopeError, ConnectorUncertainWriteError
from src.connectors.locks import ConnectorLockManager
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConfirmationGateHolder,
)
from src.connectors.protocol import AuthCallbacksProtocol, ConnectorAdapter
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from tests.connectors.test_gmail_journey import finalize_prepared
from tests.connectors.test_google_auth import build_google_context


async def test_google_registry_and_gmail_adapter_declare_operator_scope_defaults() -> None:
    """Keep the approved full Gmail and Drive consent defaults identical at the registry boundary."""
    registry: ConnectorRegistry = ConnectorRegistry()
    gmail_adapter: GmailConnectorAdapter = GmailConnectorAdapter()
    try:
        gmail_scopes: tuple[str, ...] = (
            GMAIL_SCOPE_READONLY,
            GMAIL_SCOPE_COMPOSE,
            GMAIL_SCOPE_SEND,
        )
        drive_scopes: tuple[str, ...] = (
            "https://www.googleapis.com/auth/drive",
            "https://www.googleapis.com/auth/documents",
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
        )
        assert registry.get_builtin_descriptor(connector_id="gmail").default_scopes == gmail_scopes
        assert gmail_adapter.descriptor().default_scopes == gmail_scopes
        assert (
            registry.get_builtin_descriptor(connector_id="google_drive_docs").default_scopes == drive_scopes
        )
        action_scopes = {action.action_id: action for action in gmail_adapter.actions()}
        assert all(not action.required_scopes for action in action_scopes.values())
        assert action_scopes["gmail_search_messages"].accepted_scope_sets == ((GMAIL_SCOPE_READONLY,),)
        assert action_scopes["gmail_get_message"].accepted_scope_sets == ((GMAIL_SCOPE_READONLY,),)
        assert action_scopes["gmail_get_thread"].accepted_scope_sets == ((GMAIL_SCOPE_READONLY,),)
        assert action_scopes["gmail_create_draft"].accepted_scope_sets == ((GMAIL_SCOPE_COMPOSE,),)
        assert action_scopes["gmail_send_message"].accepted_scope_sets == ((GMAIL_SCOPE_SEND,),)
        assert action_scopes["gmail_reply_to_thread"].accepted_scope_sets == (
            (GMAIL_SCOPE_READONLY, GMAIL_SCOPE_SEND),
        )
    finally:
        await gmail_adapter.close()


class RecordingGmailAdapter:
    """Implement the Gmail protocol against committed SQLite and one local HTTP recorder."""

    def __init__(self, *, base_url: str) -> None:
        """Capture the external HTTP test origin and initialize action observations."""
        self._adapter: GmailConnectorAdapter = GmailConnectorAdapter(base_url=base_url)
        self.prepare_count_by_action: dict[str, int] = {}
        self.execute_contracts: list[tuple[str, bool, bool]] = []

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Describe the real Gmail builtin connection identity."""
        return ConnectorDescriptorDAO(
            connector_id="gmail",
            display_name="Gmail",
            provider_key="google",
            supported_auth_methods=(ConnectorAuthMethod.OAUTH_PKCE,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
            default_scopes=(GMAIL_SCOPE_READONLY, GMAIL_SCOPE_COMPOSE, GMAIL_SCOPE_SEND),
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Expose the six production Gmail action declarations to SQLite tool assembly."""
        return self._adapter.actions()

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Reject authentication because the acceptance journey seeds a real SQLite connection."""
        raise NotImplementedError

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Retain the non-expiring local test credential."""
        return RefreshResultDAO(credential=context.credential)

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Perform no provider revocation in action journeys."""
        return None

    async def prepare_action(
        self, *, context: ConnectorExecutionContextDAO, action_id: str, arguments: Mapping[str, object]
    ) -> AdapterPreparedActionDAO:
        """Delegate exact preview and immutable MIME preparation to the production adapter."""
        self.prepare_count_by_action[action_id] = self.prepare_count_by_action.get(action_id, 0) + 1
        return await self._adapter.prepare_action(context=context, action_id=action_id, arguments=arguments)

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Dispatch through the real adapter and retain the Foundation mutually exclusive argument split."""
        self.execute_contracts.append((action_id, arguments is not None, prepared_action is not None))
        return await self._adapter.execute(
            context=context,
            action_id=action_id,
            arguments=arguments,
            prepared_action=prepared_action,
        )

    async def close(self) -> None:
        """Close the production adapter and its owned HTTP clients."""
        await self._adapter.close()


class ApproveGmailActionGate:
    """Approve only the exact immutable request presented by ConnectorService."""

    is_interactive: bool = True

    def __init__(self) -> None:
        """Start with no requested approvals."""
        self.requests: list[ActionConfirmationRequestDAO] = []

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Return approval bound to the exact action, call, payload and authorization fingerprint."""
        self.requests.append(request)
        return ApprovalResultDAO(
            confirmation_id=request.confirmation_id,
            tool_call_id=request.tool_call_id,
            payload_sha256=request.payload_sha256,
            authorization_fingerprint=request.authorization_fingerprint,
            approved=True,
            decision_reason="user_approved",
        )

    async def cancel_all(self, *, reason: str) -> None:
        """Own no queued or parked approvals."""
        return None

    async def close(self) -> None:
        """Own no resources."""
        return None


class RecordingGmailRegistry(ConnectorRegistry):
    """Resolve the recording Gmail adapter while retaining production descriptors and other entries."""

    def __init__(self, *, adapter: RecordingGmailAdapter) -> None:
        """Retain the adapter used to observe calls through a real connector service."""
        self._adapter: RecordingGmailAdapter = adapter

    def resolve(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str] = None,
        config: Optional[Mapping[str, object]] = None,
    ) -> ConnectorAdapter:
        """Supply the adapter for Gmail and use production resolution for every other connector."""
        if connector_id == "gmail":
            assert adapter_ref is None
            return self._adapter
        return super().resolve(connector_id=connector_id, adapter_ref=adapter_ref, config=config)


def _gmail_service_and_repository(
    *, connectors_dir: Path, adapter: RecordingGmailAdapter
) -> tuple[ConnectorService, ConnectorMetadataRepository]:
    """Assemble the real SQLite service using the injected Gmail HTTP adapter boundary."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=RecordingGmailRegistry(adapter=adapter),
        lock_manager=lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
    )
    return service, repository


def _seed_gmail_account(
    *, repository: ConnectorMetadataRepository, granted_scopes: tuple[str, ...]
) -> tuple[ProviderConnectionDAO, ProviderCredentialDAO]:
    """Build the synthetic connection facts used to publish the real disposable SQLite rows."""
    context: ConnectorExecutionContextDAO = build_google_context()
    connection: ProviderConnectionDAO = context.connection.model_copy(
        update={"granted_scopes": granted_scopes}
    )
    return connection, context.credential


async def _invoke_tool(*, tool: BaseTool, tool_call_id: str, arguments: dict[str, object]) -> ToolMessage:
    """Execute one LangChain connector tool with the real executor's call-ID envelope."""
    executor: SequentialToolExecutor = SequentialToolExecutor(tools_by_name={tool.name: tool})
    plan: ToolExecutionPlanDAO = ToolExecutionPlanDAO(
        run_concurrently=False,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": tool_call_id, "name": tool.name, "args": arguments},
                concurrency_class=ToolConcurrencyClass.MUTATING,
            )
        ],
    )
    tool_messages: list[ToolMessage] = await executor.execute(plan=plan)
    return tool_messages[0]


async def test_gmail_connector_tools_execute_search_and_message_through_real_sqlite_and_http(
    tmp_path: Path,
) -> None:
    """Run READ+ALLOW and READ+CONFIRM through real tools, ToolExecutor, service, adapter and SQLite."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    import json

    calls: list[tuple[str, str]] = []
    sent_messages: list[dict[str, object]] = []

    async def gmail(request: web.Request) -> web.Response:
        """Return fixed provider data and capture the single actual write body."""
        calls.append((request.method, request.path))
        if request.method == "POST":
            sent_messages.append(await request.json())
            if request.path.endswith("/drafts"):
                return web.json_response(
                    {"id": "draft-1", "message": {"id": "message-sent", "threadId": "thread-sent"}}
                )
            return web.json_response({"id": "message-sent", "threadId": "thread-sent"})
        if request.path.endswith("/messages"):
            return web.json_response({"messages": [{"id": "message-1", "threadId": "thread-1"}]})
        if "/threads/" in request.path:
            if request.query.get("format") == "metadata":
                return web.json_response(
                    {
                        "id": "thread-1",
                        "messages": [
                            {
                                "id": "message-1",
                                "threadId": "thread-1",
                                "payload": {
                                    "headers": [
                                        {"name": "From", "value": "sender@example.com"},
                                        {"name": "Subject", "value": "Question"},
                                        {"name": "Message-ID", "value": "<question@example.com>"},
                                    ]
                                },
                            }
                        ],
                    }
                )
            return web.json_response({"id": "thread-1", "messages": []})
        return web.json_response(
            {
                "id": "message-1",
                "threadId": "thread-1",
                "payload": {
                    "mimeType": "text/plain",
                    "headers": [
                        {"name": "From", "value": "sender@example.com"},
                        {"name": "To", "value": "user@example.com"},
                        {"name": "Subject", "value": "A useful message"},
                    ],
                    "body": {"data": "SGVsbG8="},
                },
            }
        )

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", gmail)
    async with TestServer(application) as server:
        connectors_dir: Path = tmp_path / "connectors"
        base_url: str = str(server.make_url("/")).rstrip("/")
        adapter: RecordingGmailAdapter = RecordingGmailAdapter(base_url=base_url)
        service, repository = _gmail_service_and_repository(connectors_dir=connectors_dir, adapter=adapter)
        connection, credential = _seed_gmail_account(
            repository=repository,
            granted_scopes=(GMAIL_SCOPE_READONLY, GMAIL_SCOPE_SEND, GMAIL_SCOPE_COMPOSE),
        )
        now = datetime.now(timezone.utc)
        await repository.open()
        await repository.commit_connection_atomic(
            connection=connection,
            credential=credential,
            binding=ConnectorBindingDAO(
                connector_id="gmail",
                connection_id=connection.connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=GmailConnectorAdapter().actions(),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        await service.set_policy(
            connector_id="gmail", action_id="gmail_get_message", mode=ActionPolicyMode.CONFIRM
        )
        gate_holder: ConfirmationGateHolder = ConfirmationGateHolder(gate=ApproveGmailActionGate())
        try:
            tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
                service=service, gate_holder=gate_holder, existing_tool_names=frozenset()
            )
            assert {tool.name for tool in tools} == {
                "gmail_search_messages",
                "gmail_get_message",
                "gmail_get_thread",
                "gmail_create_draft",
                "gmail_send_message",
                "gmail_reply_to_thread",
            }
            by_name: dict[str, BaseTool] = {tool.name: tool for tool in tools}
            with pytest.raises(ValidationError):
                by_name["gmail_search_messages"].get_input_schema().model_validate(
                    {"query": "in:inbox", "unknown": True}
                )

            search_message: ToolMessage = await _invoke_tool(
                tool=by_name["gmail_search_messages"],
                tool_call_id="gmail-search-call",
                arguments={"query": "in:inbox", "max_results": 5},
            )
            assert search_message.status == "success"
            assert "message-1" in str(search_message.content)
            assert adapter.prepare_count_by_action == {}
            assert adapter.execute_contracts == [("gmail_search_messages", True, False)]

            read_message: ToolMessage = await _invoke_tool(
                tool=by_name["gmail_get_message"],
                tool_call_id="gmail-read-call",
                arguments={"message_id": "message-1"},
            )
            assert read_message.status == "success"
            assert "Hello" in str(read_message.content)
            assert adapter.prepare_count_by_action == {"gmail_get_message": 1}
            assert adapter.execute_contracts[-1] == ("gmail_get_message", False, True)

            sent_tool_message: ToolMessage = await _invoke_tool(
                tool=by_name["gmail_send_message"],
                tool_call_id="gmail-send-call",
                arguments={
                    "to": ["recipient@example.com"],
                    "subject": "Approved by tool journey",
                    "body": "Send this exact body.",
                },
            )
            assert sent_tool_message.status == "success"
            assert len(sent_messages) == 1
            for action_id, arguments in (
                ("gmail_get_thread", {"thread_id": "thread-1"}),
                (
                    "gmail_create_draft",
                    {"to": ["recipient@example.com"], "subject": "Draft", "body": "Draft body"},
                ),
                ("gmail_reply_to_thread", {"thread_id": "thread-1", "body": "Reply body"}),
            ):
                result = await _invoke_tool(
                    tool=by_name[action_id], tool_call_id=action_id, arguments=dict(arguments)
                )
                assert result.status == "success", result.content
            assert len(sent_messages) == 3
            assert adapter.prepare_count_by_action == {
                "gmail_get_message": 1,
                "gmail_send_message": 1,
                "gmail_create_draft": 1,
                "gmail_reply_to_thread": 1,
            }
            with sqlite3.connect(repository.db_path) as database:
                audits = database.execute(
                    "SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid"
                ).fetchall()
            assert audits == [
                ("gmail_search_messages", "allowed", "succeeded"),
                ("gmail_get_message", "confirmed", "succeeded"),
                ("gmail_send_message", "confirmed", "succeeded"),
                ("gmail_get_thread", "allowed", "succeeded"),
                ("gmail_create_draft", "confirmed", "succeeded"),
                ("gmail_reply_to_thread", "confirmed", "succeeded"),
            ]
        finally:
            await service.close()


async def test_gmail_send_tool_with_send_scope_posts_once_and_audits_uncertain_failure(
    tmp_path: Path,
) -> None:
    """Expose a SEND-only action under its exact strict scope and retain uncertain provider outcomes."""
    calls: list[str] = []

    async def gmail(request: web.Request) -> web.Response:
        """Return an uncertain server response after counting the one dispatched POST."""
        from aiohttp import web

        calls.append(request.method)
        return web.json_response({"error": "provider did not acknowledge"}, status=503)

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    application = web.Application()
    application.router.add_post("/gmail/v1/users/me/messages/send", gmail)
    async with TestServer(application) as server:
        connectors_dir: Path = tmp_path / "connectors"
        base_url: str = str(server.make_url("/")).rstrip("/")
        adapter: RecordingGmailAdapter = RecordingGmailAdapter(base_url=base_url)
        service, repository = _gmail_service_and_repository(connectors_dir=connectors_dir, adapter=adapter)
        connection, credential = _seed_gmail_account(
            repository=repository, granted_scopes=(GMAIL_SCOPE_SEND,)
        )
        now = datetime.now(timezone.utc)
        await repository.open()
        await repository.commit_connection_atomic(
            connection=connection,
            credential=credential,
            binding=ConnectorBindingDAO(
                connector_id="gmail",
                connection_id=connection.connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=GmailConnectorAdapter().actions(),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        await service.set_policy(
            connector_id="gmail", action_id="gmail_send_message", mode=ActionPolicyMode.ALLOW
        )
        try:
            send_tool: BaseTool = next(
                tool
                for tool in ConnectorToolFactory.build_active_tools(
                    service=service, gate_holder=ConfirmationGateHolder()
                )
                if tool.name == "gmail_send_message"
            )
            message: ToolMessage = await _invoke_tool(
                tool=send_tool,
                tool_call_id="gmail-uncertain-send-call",
                arguments={
                    "to": ["recipient@example.com"],
                    "subject": "Uncertain send",
                    "body": "The provider may have accepted this.",
                },
            )
            assert message.status == "error"
            assert calls == ["POST"]
            assert adapter.prepare_count_by_action == {"gmail_send_message": 1}
            assert adapter.execute_contracts == [("gmail_send_message", False, True)]
            with sqlite3.connect(repository.db_path) as database:
                audit = database.execute(
                    "SELECT decision, outcome, summary_redacted FROM action_audit_log "
                    "WHERE action_id = 'gmail_send_message'"
                ).fetchone()
            assert audit is not None
            assert audit[:2] == ("allowed", "uncertain")
            assert "client_message_id" in audit[2]
        finally:
            await service.close()


async def test_gmail_faux_agent_searches_five_messages_and_reads_thread_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove the scripted agent uses canonical search/read/thread tools with a five-result cap."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    calls: list[tuple[str, str, dict[str, str]]] = []

    async def gmail(request: web.Request) -> web.Response:
        """Serve five search candidates, one metadata read and a thread with explicit evidence."""
        calls.append((request.method, request.path, dict(request.query)))
        if request.path.endswith("/messages"):
            assert request.query["maxResults"] == "5"
            return web.json_response(
                {
                    "messages": [
                        {"id": f"message-{index}", "threadId": f"thread-{index}"} for index in range(1, 6)
                    ],
                    "resultSizeEstimate": 5,
                }
            )
        if "/threads/" in request.path:
            return web.json_response(
                {
                    "id": "thread-5",
                    "messages": [
                        {
                            "id": "message-5",
                            "threadId": "thread-5",
                            "payload": {
                                "mimeType": "text/plain",
                                "headers": [
                                    {"name": "From", "value": "sender@example.com"},
                                    {"name": "Subject", "value": "Question"},
                                ],
                                "body": {"data": "SGVsbG8="},
                            },
                        }
                    ],
                }
            )
        return web.json_response(
            {
                "id": "message-5",
                "threadId": "thread-5",
                "payload": {
                    "mimeType": "text/plain",
                    "headers": [
                        {"name": "From", "value": "sender@example.com"},
                        {"name": "Subject", "value": "Question"},
                    ],
                    "body": {"data": "SGVsbG8="},
                },
            }
        )

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", gmail)
    connectors_dir: Path = tmp_path / "connectors"
    auth_file: Path = tmp_path / "auth" / "authentication.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text(
        '{"providers":{"openai":{"provider":"openai","auth_type":"api_key",'
        '"access_token":"session-test-openai-key"}}}',
        encoding="utf-8",
    )
    monkeypatch.setenv("SLO_AUTH_FILE", str(auth_file))
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))

    async with TestServer(application) as server:
        base_url: str = str(server.make_url("/")).rstrip("/")
        adapter: RecordingGmailAdapter = RecordingGmailAdapter(base_url=base_url)
        service, repository = _gmail_service_and_repository(connectors_dir=connectors_dir, adapter=adapter)
        connection, credential = _seed_gmail_account(
            repository=repository, granted_scopes=(GMAIL_SCOPE_READONLY,)
        )
        now = datetime.now(timezone.utc)
        await repository.open()
        await repository.commit_connection_atomic(
            connection=connection,
            credential=credential,
            binding=ConnectorBindingDAO(
                connector_id="gmail",
                connection_id=connection.connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=GmailConnectorAdapter().actions(),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        model: FauxChatModel = FauxChatModel(
            responses=[
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="gmail_search_messages",
                            args={"query": "in:inbox", "max_results": 5},
                            call_id="fetch-five",
                        )
                    ]
                ),
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="gmail_get_thread",
                            args={"thread_id": "thread-5"},
                            call_id="read-thread-evidence",
                        )
                    ]
                ),
                FauxChatModel.assistant_message(
                    content="I inspected the five most recent candidates and read the last thread."
                ),
            ]
        )
        agent: SloAgent = SloAgent(
            llm=model,
            cwd=str(tmp_path),
            connector_service=service,
            gate_holder=ConfirmationGateHolder(),
        )
        session: SloAgentSession = SloAgentSession(
            agent=agent,
            workdir=tmp_path,
            session_id=str(uuid4()),
            enable_history=False,
        )
        try:
            events = [event async for event in session.invoke(text="Fetch my last 5 unanswered emails")]
            tool_results = [event for event in events if event.kind == "tool_result"]
            assert [event.tool_name for event in tool_results] == [
                "gmail_search_messages",
                "gmail_get_thread",
            ]
            assert all(event.tool_call_id for event in tool_results)
            assert any(
                method == "GET" and path.endswith("/messages") and query.get("maxResults") == "5"
                for method, path, query in calls
            )
            assert any(path.endswith("/threads/thread-5") for _method, path, _query in calls)
            assert len([entry for entry in calls if "/messages/" in entry[1]]) == 5
            search_result = json.loads(str(tool_results[0].content))
            assert len(search_result["data"]["messages"]) == 5
            assert search_result["data"]["result_size_estimate"] == 5
            assert "Hello" in str(tool_results[1].content)
        finally:
            await session.close_agent_resources()
            await service.close()


async def test_gmail_cancelled_post_preserves_durable_reconciliation(
    tmp_path: Path,
) -> None:
    """Expose a SEND-only action under its exact strict scope and retain uncertain provider outcomes."""
    calls: list[str] = []
    dispatched: asyncio.Event = asyncio.Event()
    release: asyncio.Event = asyncio.Event()

    async def gmail(request: web.Request) -> web.Response:
        """Return an uncertain server response after counting the one dispatched POST."""
        from aiohttp import web

        calls.append(request.method)
        dispatched.set()
        await release.wait()
        return web.json_response({"id": "sent", "threadId": "thread"})

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    application = web.Application()
    application.router.add_post("/gmail/v1/users/me/messages/send", gmail)
    async with TestServer(application) as server:
        connectors_dir: Path = tmp_path / "connectors"
        base_url: str = str(server.make_url("/")).rstrip("/")
        adapter: RecordingGmailAdapter = RecordingGmailAdapter(base_url=base_url)
        service, repository = _gmail_service_and_repository(connectors_dir=connectors_dir, adapter=adapter)
        connection, credential = _seed_gmail_account(
            repository=repository, granted_scopes=(GMAIL_SCOPE_SEND,)
        )
        now = datetime.now(timezone.utc)
        await repository.open()
        await repository.commit_connection_atomic(
            connection=connection,
            credential=credential,
            binding=ConnectorBindingDAO(
                connector_id="gmail",
                connection_id=connection.connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=GmailConnectorAdapter().actions(),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        await service.set_policy(
            connector_id="gmail", action_id="gmail_send_message", mode=ActionPolicyMode.ALLOW
        )
        try:
            send_tool: BaseTool = next(
                tool
                for tool in ConnectorToolFactory.build_active_tools(
                    service=service, gate_holder=ConfirmationGateHolder()
                )
                if tool.name == "gmail_send_message"
            )
            task = asyncio.create_task(
                _invoke_tool(
                    tool=send_tool,
                    tool_call_id="gmail-uncertain-send-call",
                    arguments={
                        "to": ["recipient@example.com"],
                        "subject": "Uncertain send",
                        "body": "The provider may have accepted this.",
                    },
                )
            )
            async with asyncio.timeout(5):
                await dispatched.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            assert calls == ["POST"]
            assert adapter.prepare_count_by_action == {"gmail_send_message": 1}
            assert adapter.execute_contracts == [("gmail_send_message", False, True)]
            with sqlite3.connect(repository.db_path) as database:
                audit = database.execute(
                    "SELECT decision, outcome, summary_redacted FROM action_audit_log "
                    "WHERE action_id = 'gmail_send_message'"
                ).fetchone()
            assert audit is not None
            assert audit[:2] == ("allowed", "uncertain")
            assert "client_message_id" in audit[2]
        finally:
            release.set()
            await service.close()


@pytest.mark.parametrize("failure", ["missing_scope", "deny", "headless"])
async def test_gmail_reply_stage_a_blocks_without_http(tmp_path: Path, failure: str) -> None:
    """Reject reply before metadata preparation even when local ALLOW cannot supply a scope."""
    from aiohttp.test_utils import TestServer

    calls: list[str] = []

    async def gmail(request: web.Request) -> web.Response:
        """Record any forbidden provider contact."""
        calls.append(request.path)
        return web.json_response({})

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", gmail)
    async with TestServer(application) as server:
        adapter = RecordingGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = _gmail_service_and_repository(
            connectors_dir=tmp_path / "connectors", adapter=adapter
        )
        scopes = (
            (GMAIL_SCOPE_READONLY,)
            if failure == "missing_scope"
            else (GMAIL_SCOPE_READONLY, GMAIL_SCOPE_SEND)
        )
        connection, credential = _seed_gmail_account(repository=repository, granted_scopes=scopes)
        now = datetime.now(timezone.utc)
        await repository.open()
        await repository.commit_connection_atomic(
            connection=connection,
            credential=credential,
            binding=ConnectorBindingDAO(
                connector_id="gmail",
                connection_id=connection.connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                cached_actions=adapter.actions(),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
        try:
            if failure != "headless":
                await service.set_policy(
                    connector_id="gmail",
                    action_id="gmail_reply_to_thread",
                    mode=ActionPolicyMode.ALLOW if failure == "missing_scope" else ActionPolicyMode.DENY,
                )
            tools = ConnectorToolFactory.build_active_tools(
                service=service, gate_holder=ConfirmationGateHolder()
            )
            message = await _invoke_tool(
                tool=next(tool for tool in tools if tool.name == "gmail_reply_to_thread"),
                tool_call_id="blocked-reply",
                arguments={"thread_id": "thread-1", "body": "Never sent"},
            )
            assert message.status == "error"
            assert calls == []
            assert adapter.prepare_count_by_action == {}
            assert adapter.execute_contracts == []
            with sqlite3.connect(repository.db_path) as database:
                assert database.execute("SELECT decision, outcome FROM action_audit_log").fetchall() == [
                    (
                        {
                            "missing_scope": "denied_scope",
                            "deny": "denied_policy",
                            "headless": "denied_headless",
                        }[failure],
                        "blocked",
                    )
                ]
        finally:
            await service.close()
