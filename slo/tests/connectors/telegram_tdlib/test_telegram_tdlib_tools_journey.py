"""Telegram read and confirmed-send actions on committed connections from the real ConnectorService."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from src.agents.providers import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.connectors.adapters.telegram_tdlib.adapter import TelegramTdlibConnectorAdapter
from src.tui.components.chat_transcript.component import ChatTranscriptComponent
from src.tui.widgets.tool_execution_block import ToolExecutionBlock
from src.connectors.adapters.telegram_tdlib.client import PARTIAL_CHAT_LIST_WARNING, TdlibUncertainSendError
from src.connectors.adapters.telegram_tdlib.config import TdlibSessionKeyCodec
from src.connectors.dao import SessionLeaseTokenDAO
from src.connectors.locks import ConnectorLockManager
from src.connectors.adapters.telegram_tdlib.dao import (
    TelegramGetChatMessagesArgsDAO,
    TelegramListChatsArgsDAO,
    TelegramReplyMessageArgsDAO,
    TelegramSearchChatsArgsDAO,
    TelegramSearchMessagesArgsDAO,
    TelegramSendMessageArgsDAO,
)
from src.connectors.dao import (
    ActionPolicyMode,
    AdapterPreparedActionDAO,
    ConnectionStatusDAO,
    ConnectorActionResultDAO,
    ConnectorExecutionContextDAO,
    PreparedActionDAO,
    canonical_json_bytes,
)
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorTransportError,
    ConnectorUncertainWriteError,
    UnknownConnectorActionError,
)
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.service import ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from tests.connectors.adapters.google_drive_docs._google_pilot import (
    invoke_tool,
    run_google_tui,
    scripted_tool_turns,
)
from tests.connectors.telegram_tdlib._fake_tdlib import FakeTdlibTransport, FakeTelegramAccount
from tests.connectors.telegram_tdlib._telegram_service import (
    API_HASH,
    ScriptedTelegramCallbacks,
    build_connect_request,
    build_telegram_adapter,
    build_telegram_connector_service,
    find_execution_context,
    read_database_rows,
)

_CHAT_TITLES: list[tuple[int, str]] = [
    (101, "Alpha"),
    (102, "Beta team"),
    (103, "Gamma"),
    (104, "Delta"),
    (105, "Beta news"),
]
_MESSAGES_BY_CHAT_ID: dict[int, list[tuple[int, str]]] = {
    101: [(10, "ten news"), (9, "nine"), (8, "eight news")],
    102: [(20, "twenty news"), (18, "eighteen"), (17, "seventeen")],
}


@pytest.fixture(autouse=True)
def telegram_tdlib_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide synthetic TDLib application credentials for every journey."""
    monkeypatch.setenv("SLO_TELEGRAM_TDLIB_API_ID", "999999")
    monkeypatch.setenv("SLO_TELEGRAM_TDLIB_API_HASH", API_HASH)


class PausingTelegramSessionLockManager(ConnectorLockManager):
    """Pause one adapter session-lease admission while real connector teardown settles."""

    def __init__(self, *, locks_dir: Path) -> None:
        """Build a real lock manager with a one-shot test-owned session-lock barrier."""
        super().__init__(locks_dir=locks_dir)
        self.pause_connection_id: Optional[str] = None
        self.session_admission_reached: asyncio.Event = asyncio.Event()
        self.release_session_admission: asyncio.Event = asyncio.Event()

    @asynccontextmanager
    async def session_lease(
        self,
        *,
        connection_id: str,
        borrowed_lease: Optional[SessionLeaseTokenDAO] = None,
    ) -> AsyncIterator[SessionLeaseTokenDAO]:
        """Wait before acquiring the one selected lease, then delegate to real cross-process locking."""
        if self.pause_connection_id == connection_id:
            self.pause_connection_id = None
            self.session_admission_reached.set()
            await self.release_session_admission.wait()
        async with super().session_lease(
            connection_id=connection_id,
            borrowed_lease=borrowed_lease,
        ) as session_lease:
            yield session_lease


class ConnectedTelegramAccount:
    """A committed Telegram connection, its real service, adapter and fake TDLib boundary."""

    def __init__(self, *, connectors_dir: Path, account: FakeTelegramAccount) -> None:
        """Assemble the service and adapter over the account's fake TDLib transport."""
        self.connectors_dir: Path = connectors_dir
        self.account: FakeTelegramAccount = account
        self.transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
        self.callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks()
        self.telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
            connectors_dir=connectors_dir, transport=self.transport, request_timeout_seconds=0.5
        )
        self.service: ConnectorService = build_telegram_connector_service(
            connectors_dir=connectors_dir, telegram_adapter=self.telegram_adapter
        )
        self.connection_id: str = ""

    async def connect(
        self, *, requested_scopes: tuple[str, ...] = ("telegram.read", "telegram.send")
    ) -> None:
        """Connect through the real service and remember the committed connection id."""
        connection_status: ConnectionStatusDAO = await self.service.connect(
            request=build_connect_request(requested_scopes=requested_scopes),
            callbacks=self.callbacks,
        )
        self.connection_id = str(connection_status.connection_id)

    async def find_context(self) -> ConnectorExecutionContextDAO:
        """Read the committed execution context back from connectors.db."""
        return await find_execution_context(
            connectors_dir=self.connectors_dir, connection_id=self.connection_id
        )

    async def read(self, *, action_id: str, arguments: Mapping[str, object]) -> ConnectorActionResultDAO:
        """Execute a READ+ALLOW action with raw arguments."""
        return await self.telegram_adapter.execute(
            context=await self.find_context(), action_id=action_id, arguments=arguments
        )

    async def prepare(self, *, action_id: str, arguments: Mapping[str, object]) -> PreparedActionDAO:
        """Prepare an action and finalize it the way the connector service stamps integrity."""
        adapter_prepared_action: AdapterPreparedActionDAO = await self.telegram_adapter.prepare_action(
            context=await self.find_context(), action_id=action_id, arguments=arguments
        )
        return _finalize_prepared_action(adapter_prepared_action=adapter_prepared_action)

    async def send(self, *, action_id: str, arguments: Mapping[str, object]) -> ConnectorActionResultDAO:
        """Prepare then execute a confirmed MUTATING action."""
        prepared_action: PreparedActionDAO = await self.prepare(action_id=action_id, arguments=arguments)
        return await self.telegram_adapter.execute(
            context=await self.find_context(), action_id=action_id, prepared_action=prepared_action
        )

    def count_requests(self, *, request_type: str) -> int:
        """Count recorded TDLib requests of one type."""
        return self.transport.request_types().count(request_type)

    async def close(self) -> None:
        """Close the adapter's warm clients, then the service."""
        await self.service.close()


def _finalize_prepared_action(*, adapter_prepared_action: AdapterPreparedActionDAO) -> PreparedActionDAO:
    """Stamp the integrity digest exactly as ``PreparedActionDAO.verify_integrity`` recomputes it."""
    payload_sha256: str = hashlib.sha256(
        canonical_json_bytes(
            value=(
                adapter_prepared_action.connector_id,
                adapter_prepared_action.action_id,
                adapter_prepared_action.canonical_arguments_json,
                adapter_prepared_action.wire_plan_json,
                adapter_prepared_action.wire_plan_steps,
                adapter_prepared_action.confirmation_preview,
            )
        )
    ).hexdigest()
    prepared_action: PreparedActionDAO = PreparedActionDAO(
        **adapter_prepared_action.model_dump(),
        authorization_fingerprint="0" * 64,
        payload_sha256=payload_sha256,
    )
    prepared_action.verify_integrity()
    return prepared_action


def _advance_committed_credential_version(*, connectors_dir: Path) -> None:
    """Advance the committed credential generation in connectors.db, as a credential commit would.

    ``ConnectorService.refresh`` cannot do this for Telegram yet: the foundation refresher requires an
    OAuth refresh token (reported as an integration finding).
    """
    database_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    try:
        database_connection.execute(
            "UPDATE provider_connections SET credential_version = credential_version + 1"
        )
        database_connection.execute(
            "UPDATE provider_credentials SET credential_version = credential_version + 1"
        )
        database_connection.commit()
    finally:
        database_connection.close()


@pytest.fixture
async def connected_account(tmp_path: Path) -> AsyncIterator[ConnectedTelegramAccount]:
    """Connect a synthetic Telegram account with chats and history through the real service."""
    connected: ConnectedTelegramAccount = ConnectedTelegramAccount(
        connectors_dir=tmp_path / "connectors",
        account=FakeTelegramAccount(
            chat_titles_by_list={"main": list(_CHAT_TITLES), "archive": []},
            messages_by_chat_id={
                chat_id: list(messages) for chat_id, messages in _MESSAGES_BY_CHAT_ID.items()
            },
        ),
    )
    await connected.connect()
    yield connected
    connected.transport.release_withheld_closed()
    await asyncio.sleep(0.05)
    try:
        await connected.close()
    except Exception:
        pass


def _list_result_items(
    *, action_result: ConnectorActionResultDAO, field_name: str
) -> list[dict[str, object]]:
    """Return the JSON objects of one list field in an action result."""
    result_items: object = action_result.data[field_name]
    assert isinstance(result_items, list)
    return [result_item for result_item in result_items if isinstance(result_item, dict)]


def _message_ids(*, action_result: ConnectorActionResultDAO) -> list[int]:
    """Return the message ids of a message-list result."""
    return [
        int(str(message["message_id"]))
        for message in _list_result_items(action_result=action_result, field_name="messages")
    ]


def _chat_ids(*, action_result: ConnectorActionResultDAO) -> list[int]:
    """Return the chat ids of a chat-list result."""
    return [
        int(str(chat["chat_id"]))
        for chat in _list_result_items(action_result=action_result, field_name="chats")
    ]


async def test_all_six_factory_tools_validate_schemas_and_reject_invalid_inputs_before_tdlib(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """WHEN factory tools receive invalid Telegram arguments, THEN they fail before any TDLib request."""
    async with asyncio.timeout(30.0):
        gate_holder: ConfirmationGateHolder = ConfirmationGateHolder()
        telegram_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=gate_holder
        )
        telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
        expected_tool_names: set[str] = {
            "telegram_list_chats",
            "telegram_search_chats",
            "telegram_get_chat_messages",
            "telegram_search_messages",
            "telegram_send_message",
            "telegram_reply_message",
        }
        assert set(telegram_tools_by_name) == expected_tool_names
        for telegram_tool in telegram_tools:
            action_spec = next(
                action_spec
                for action_spec in connected_account.telegram_adapter.actions()
                if action_spec.action_id == telegram_tool.name
            )
            ConnectorToolFactory.ensure_supported_schema(schema=action_spec.input_json_schema)

        reply_schema = telegram_tools_by_name["telegram_reply_message"].args_schema
        assert reply_schema is not None
        reply_json_schema: dict[str, object] = reply_schema.model_json_schema()
        reply_fields: dict[str, object] = reply_json_schema["properties"]
        assert reply_fields["reply_to_message_id"]["minimum"] == 1
        search_schema = telegram_tools_by_name["telegram_search_messages"].args_schema
        assert search_schema is not None
        search_json_schema: dict[str, object] = search_schema.model_json_schema()
        assert "anyOf" in search_json_schema["properties"]["chat_id"]
        search_schema.model_validate({"query": "news", "chat_id": None, "chat_list": None})

        request_count_before_invalid: int = len(connected_account.transport.requests)
        invalid_tool_arguments: tuple[tuple[str, dict[str, object]], ...] = (
            ("telegram_list_chats", {"limit": True}),
            ("telegram_get_chat_messages", {"chat_id": 2**53}),
            ("telegram_search_chats", {"query": "  "}),
            ("telegram_search_messages", {"query": "news", "from_message_id": 1}),
            (
                "telegram_reply_message",
                {"chat_id": 101, "reply_to_message_id": 0, "text": "reply"},
            ),
            ("telegram_send_message", {"chat_id": 101, "text": "  "}),
        )
        for tool_name, arguments in invalid_tool_arguments:
            tool_message: ToolMessage = await invoke_tool(
                tool=telegram_tools_by_name[tool_name],
                tool_call_id=f"invalid-{tool_name}",
                arguments=arguments,
            )
            assert tool_message.status == "error"
        assert len(connected_account.transport.requests) == request_count_before_invalid
        await connected_account.service.close()


async def test_agent_session_reads_chats_and_history_through_factory_and_executor(
    *, connected_account: ConnectedTelegramAccount, caplog: pytest.LogCaptureFixture
) -> None:
    """WHEN FauxChatModel requests two Telegram reads, THEN the session returns data and audits success."""
    async with asyncio.timeout(30.0):
        gate_holder: ConfirmationGateHolder = ConfirmationGateHolder()
        telegram_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=gate_holder
        )
        faux_model: FauxChatModel = FauxChatModel(
            responses=[
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="telegram_list_chats", args={"limit": 2}, call_id="telegram-chats"
                        )
                    ]
                ),
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="telegram_get_chat_messages",
                            args={"chat_id": 101, "limit": 2},
                            call_id="telegram-history",
                        )
                    ]
                ),
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="telegram_search_chats",
                            args={"query": "beta", "limit": 2},
                            call_id="telegram-search-chats",
                        )
                    ]
                ),
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="telegram_search_messages",
                            args={"query": "news", "chat_id": 101, "limit": 2},
                            call_id="telegram-search-messages",
                        )
                    ]
                ),
                FauxChatModel.assistant_message(content="Telegram reads complete."),
            ]
        )
        agent: SloAgent = SloAgent(
            llm=faux_model,
            cwd=str(connected_account.connectors_dir.parent),
            tools=telegram_tools,
            connector_service=connected_account.service,
            gate_holder=gate_holder,
        )
        session: SloAgentSession = SloAgentSession(
            agent=agent,
            workdir=connected_account.connectors_dir.parent,
            session_id="telegram-tool-path-session",
            enable_history=False,
        )
        try:
            session_events = [
                event async for event in session.invoke(text="List chats, then read the first chat history.")
            ]
            tool_results = [event for event in session_events if event.kind == "tool_result"]
            assert [event.tool_call_id for event in tool_results] == [
                "telegram-chats",
                "telegram-history",
                "telegram-search-chats",
                "telegram-search-messages",
            ]
            assert "Alpha" in str(tool_results[0].content)
            assert "Beta team" in str(tool_results[0].content)
            assert "ten news" in str(tool_results[1].content)
            assert "nine" in str(tool_results[1].content)
            assert "Beta team" in str(tool_results[2].content)
            assert "Beta news" in str(tool_results[2].content)
            assert "ten news" in str(tool_results[3].content)
            audit_rows = read_database_rows(
                connectors_dir=connected_account.connectors_dir,
                query=(
                    "SELECT action_id, decision, outcome, summary_redacted "
                    "FROM action_audit_log ORDER BY rowid"
                ),
            )
            assert [audit_row[:3] for audit_row in audit_rows] == [
                ("telegram_list_chats", "allowed", "succeeded"),
                ("telegram_get_chat_messages", "allowed", "succeeded"),
                ("telegram_search_chats", "allowed", "succeeded"),
                ("telegram_search_messages", "allowed", "succeeded"),
            ]
            session_key_rows = read_database_rows(
                connectors_dir=connected_account.connectors_dir,
                query="SELECT session_key FROM provider_credentials",
            )
            session_key: str = str(session_key_rows[0][0])
            derived_database_key: str = TdlibSessionKeyCodec.encode_tdlib_db_key_base64(
                session_key=session_key
            )
            exposed_content: str = " ".join(str(tool_result.content) for tool_result in tool_results)
            persisted_audit_text: str = str(audit_rows)
            assert len(audit_rows[0][3]) <= 512
            for secret_value in (
                API_HASH,
                session_key,
                derived_database_key,
                "+15550001234",
                "24680",
                "correct horse battery",
            ):
                assert secret_value not in exposed_content
                assert secret_value not in persisted_audit_text
                assert secret_value not in caplog.text
        finally:
            await session.close_agent_resources()
            await connected_account.service.close()


@pytest.mark.parametrize("decision", ["approve", "deny", "headless"])
async def test_agent_tool_read_confirmation_waits_for_approval_and_fails_closed(
    *,
    connected_account: ConnectedTelegramAccount,
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
) -> None:
    """WHEN Telegram list reads require confirmation, THEN only TUI approval performs TDLib I/O."""
    async with asyncio.timeout(45.0):
        await connected_account.service.set_policy(
            connector_id="telegram_tdlib",
            action_id="telegram_list_chats",
            mode=ActionPolicyMode.CONFIRM,
        )
        request_count_before: int = len(connected_account.transport.requests)
        audit_rows_before = read_database_rows(
            connectors_dir=connected_account.connectors_dir,
            query="SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid",
        )
        audit_before: int = len(audit_rows_before)
        if decision == "headless":
            telegram_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
                service=connected_account.service,
                gate_holder=ConfirmationGateHolder(),
            )
            telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
            tool_message: ToolMessage = await invoke_tool(
                tool=telegram_tools_by_name["telegram_list_chats"],
                tool_call_id="telegram-read-headless",
                arguments={"limit": 1},
            )
            assert tool_message.status == "error"
        else:
            faux_model: FauxChatModel = scripted_tool_turns(
                calls=[("telegram_list_chats", {"limit": 1}, f"telegram-read-{decision}")]
            )
            async with run_google_tui(
                workdir=connected_account.connectors_dir.parent,
                service=connected_account.service,
                model=faux_model,
                size=(80, 24),
                monkeypatch=monkeypatch,
            ) as journey:
                await journey.submit_prompt(text=f"Read chats with {decision}.")
                confirmation_screen = await journey.await_confirmation()
                assert len(connected_account.transport.requests) == request_count_before
                painted_preview: str = await journey.painted_preview(screen=confirmation_screen)
                assert "Telegram" in painted_preview
                assert "Chat List" in painted_preview
                await journey.settle(screen=confirmation_screen, decision=decision)

        audit_rows = read_database_rows(
            connectors_dir=connected_account.connectors_dir,
            query="SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid",
        )
        outcome = audit_rows[audit_before:]
        expected_decision: str = {
            "approve": "confirmed",
            "deny": "denied_user",
            "headless": "denied_headless",
        }[decision]
        expected_outcome: str = "succeeded" if decision == "approve" else "blocked"
        assert outcome == [("telegram_list_chats", expected_decision, expected_outcome)]
        expected_new_request_count: int = 6 if decision == "approve" else 0
        assert len(connected_account.transport.requests) - request_count_before == expected_new_request_count


@pytest.mark.parametrize(
    ("action_id", "arguments", "expected_reply_to_message_id"),
    [
        ("telegram_send_message", {"chat_id": 102, "text": "hello"}, 0),
        (
            "telegram_reply_message",
            {"chat_id": 101, "reply_to_message_id": 9, "text": "On my way"},
            9,
        ),
    ],
)
@pytest.mark.ci_excluded(reason="flaky")
async def test_agent_tool_approved_send_reports_final_server_message_and_v180_reply_shape(
    *,
    connected_account: ConnectedTelegramAccount,
    monkeypatch: pytest.MonkeyPatch,
    action_id: str,
    arguments: dict[str, object],
    expected_reply_to_message_id: int,
) -> None:
    """WHEN an operator approves a Telegram send, THEN one v1.8.0 write returns its final server id."""
    async with asyncio.timeout(45.0):
        connected_account.account.send_outcome = "early_succeeded"
        faux_model: FauxChatModel = scripted_tool_turns(
            calls=[(action_id, arguments, f"approved-{action_id}")]
        )
        request_count_before: int = len(connected_account.transport.requests)
        async with run_google_tui(
            workdir=connected_account.connectors_dir.parent,
            service=connected_account.service,
            model=faux_model,
            size=(80, 24),
            monkeypatch=monkeypatch,
        ) as journey:
            await journey.submit_prompt(text=f"Approve {action_id}.")
            confirmation_screen = await journey.await_confirmation()
            assert len(connected_account.transport.requests) == request_count_before
            painted_preview: str = await journey.painted_preview(screen=confirmation_screen)
            assert "hello" in painted_preview or "On my way" in painted_preview
            await journey.settle(screen=confirmation_screen, decision="approve")
            telegram_transcript: ChatTranscriptComponent = journey.app.query_one(ChatTranscriptComponent)
            tool_execution_blocks = list(telegram_transcript.query(ToolExecutionBlock))
            approved_tool_block: ToolExecutionBlock = next(
                block for block in tool_execution_blocks if block.tool_call_id == f"approved-{action_id}"
            )
            assert '"message_id":901' in approved_tool_block.get_copyable_text()
            assert '"delivery_status":"sent"' in approved_tool_block.get_copyable_text()

        send_requests: list[dict[str, object]] = [
            tdlib_request
            for tdlib_request in connected_account.transport.requests
            if tdlib_request["@type"] == "sendMessage"
        ]
        assert len(send_requests) == 1
        assert send_requests[0]["reply_to_message_id"] == expected_reply_to_message_id
        assert "reply_to" not in send_requests[0]
        audit_rows = read_database_rows(
            connectors_dir=connected_account.connectors_dir,
            query="SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid",
        )
        assert audit_rows[-1] == (action_id, "confirmed", "succeeded")


async def test_agent_tool_send_permissions_headless_confirmation_and_explicit_allow(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """WHEN Telegram send is unscoped or headless-confirmed, THEN it is blocked before TDLib."""
    async with asyncio.timeout(30.0):
        read_only_account: ConnectedTelegramAccount = ConnectedTelegramAccount(
            connectors_dir=connected_account.connectors_dir.parent / "read-only-connectors",
            account=FakeTelegramAccount(chat_titles_by_list={"main": list(_CHAT_TITLES)}),
        )
        await read_only_account.connect(requested_scopes=("telegram.read",))
        read_only_tools = ConnectorToolFactory.build_active_tools(
            service=read_only_account.service, gate_holder=ConfirmationGateHolder()
        )
        read_only_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in read_only_tools}
        read_only_requests_before: int = len(read_only_account.transport.requests)
        read_only_messages: list[ToolMessage] = [
            await invoke_tool(
                tool=read_only_tools_by_name[action_id],
                tool_call_id=f"{action_id}-read-only-scope",
                arguments=arguments,
            )
            for action_id, arguments in (
                ("telegram_send_message", {"chat_id": 101, "text": "must not send"}),
                (
                    "telegram_reply_message",
                    {"chat_id": 101, "reply_to_message_id": 9, "text": "must not reply"},
                ),
            )
        ]
        assert all(tool_message.status == "error" for tool_message in read_only_messages)
        assert len(read_only_account.transport.requests) == read_only_requests_before
        assert read_database_rows(
            connectors_dir=read_only_account.connectors_dir,
            query="SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid",
        ) == [
            ("telegram_send_message", "denied_scope", "blocked"),
            ("telegram_reply_message", "denied_scope", "blocked"),
        ]

        telegram_tools = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=ConfirmationGateHolder()
        )
        telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
        full_scope_requests_before: int = len(connected_account.transport.requests)
        headless_messages: list[ToolMessage] = [
            await invoke_tool(
                tool=telegram_tools_by_name[action_id],
                tool_call_id=f"{action_id}-headless-confirmation",
                arguments=arguments,
            )
            for action_id, arguments in (
                ("telegram_send_message", {"chat_id": 101, "text": "headless must not send"}),
                (
                    "telegram_reply_message",
                    {"chat_id": 101, "reply_to_message_id": 9, "text": "headless must not reply"},
                ),
            )
        ]
        assert all(tool_message.status == "error" for tool_message in headless_messages)
        assert len(connected_account.transport.requests) == full_scope_requests_before
        assert read_database_rows(
            connectors_dir=connected_account.connectors_dir,
            query="SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid",
        )[-2:] == [
            ("telegram_send_message", "denied_headless", "blocked"),
            ("telegram_reply_message", "denied_headless", "blocked"),
        ]

        await connected_account.service.set_policy(
            connector_id="telegram_tdlib",
            action_id="telegram_send_message",
            mode=ActionPolicyMode.ALLOW,
        )
        connected_account.account.send_outcome = "early_succeeded"
        allowed_headless_message: ToolMessage = await invoke_tool(
            tool=telegram_tools_by_name["telegram_send_message"],
            tool_call_id="telegram-send-allow",
            arguments={"chat_id": 101, "text": "explicit allow"},
        )
        assert allowed_headless_message.status == "success"
        assert connected_account.transport.request_types().count("sendMessage") == 1
        assert read_database_rows(
            connectors_dir=connected_account.connectors_dir,
            query="SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid",
        )[-1] == ("telegram_send_message", "allowed", "succeeded")
        await read_only_account.service.close()


async def test_agent_tool_failed_send_is_audited_without_retry(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """WHEN TDLib reports updateMessageSendFailed, THEN the send is audited failed and never retried."""
    async with asyncio.timeout(30.0):
        connected_account.account.send_outcome = "pending_then_failed"
        await connected_account.service.set_policy(
            connector_id="telegram_tdlib",
            action_id="telegram_send_message",
            mode=ActionPolicyMode.ALLOW,
        )
        telegram_tools = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=ConfirmationGateHolder()
        )
        telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
        tool_message: ToolMessage = await invoke_tool(
            tool=telegram_tools_by_name["telegram_send_message"],
            tool_call_id="telegram-send-failed",
            arguments={"chat_id": 102, "text": "definitely failed"},
        )
        assert tool_message.status == "error"
        assert "tdlib_send_failed_400" in str(tool_message.content)
        assert connected_account.transport.request_types().count("sendMessage") == 1
        assert read_database_rows(
            connectors_dir=connected_account.connectors_dir,
            query="SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid",
        )[-1] == ("telegram_send_message", "allowed", "failed")


@pytest.mark.xfail(
    strict=True,
    reason="Adapter-local IDs are lost on CancelledError; owner src/connectors/adapters/telegram_tdlib/adapter.py:564-568",
)
async def test_agent_tool_cancel_after_send_audits_uncertain_without_retry(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """WHEN the agent tool is cancelled after sendMessage, THEN uncertainty is audited and no retry occurs."""
    async with asyncio.timeout(30.0):
        connected_account.account.send_outcome = "pending_forever"
        await connected_account.service.set_policy(
            connector_id="telegram_tdlib",
            action_id="telegram_send_message",
            mode=ActionPolicyMode.ALLOW,
        )
        telegram_tools = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=ConfirmationGateHolder()
        )
        telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
        cancelled_tool_call: asyncio.Task[ToolMessage] = asyncio.create_task(
            invoke_tool(
                tool=telegram_tools_by_name["telegram_send_message"],
                tool_call_id="telegram-send-cancelled-after-dispatch",
                arguments={"chat_id": 102, "text": "may be delivered"},
            )
        )
        async with asyncio.timeout(5.0):
            while connected_account.transport.request_types().count("sendMessage") != 1:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        cancelled_tool_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_tool_call
        assert connected_account.transport.request_types().count("sendMessage") == 1
        audit_rows = read_database_rows(
            connectors_dir=connected_account.connectors_dir,
            query="SELECT action_id, decision, outcome, summary_redacted FROM action_audit_log ORDER BY rowid",
        )
        assert audit_rows[-1][:3] == ("telegram_send_message", "allowed", "uncertain")
        assert '"chat_id":"102"' in str(audit_rows[-1][3])
        assert '"temporary_message_id"' in str(audit_rows[-1][3])
        assert connected_account.transport.request_types().count("sendMessage") == 1


async def test_agent_tool_uncertain_send_audits_reconciliation_ids_without_retry(
    *, connected_account: ConnectedTelegramAccount, caplog: pytest.LogCaptureFixture
) -> None:
    """WHEN TDLib never confirms a sent message, THEN the tool audits uncertainty and warns against resend."""
    async with asyncio.timeout(30.0):
        connected_account.account.send_outcome = "pending_forever"
        await connected_account.service.set_policy(
            connector_id="telegram_tdlib",
            action_id="telegram_send_message",
            mode=ActionPolicyMode.ALLOW,
        )
        telegram_tools = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=ConfirmationGateHolder()
        )
        telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
        tool_message: ToolMessage = await invoke_tool(
            tool=telegram_tools_by_name["telegram_send_message"],
            tool_call_id="telegram-uncertain-send",
            arguments={"chat_id": 102, "text": "possibly delivered"},
        )
        assert tool_message.status == "error"
        uncertain_message: dict[str, object] = json.loads(
            str(tool_message.content).removeprefix("Error: connector_action_failed: ")
        )
        assert uncertain_message["outcome_uncertain"] is True
        assert uncertain_message["reconciliation_ids"]["chat_id"] == "102"
        assert "temporary_message_id" in uncertain_message["reconciliation_ids"]
        assert connected_account.transport.request_types().count("sendMessage") == 1
        assert read_database_rows(
            connectors_dir=connected_account.connectors_dir,
            query="SELECT action_id, decision, outcome, summary_redacted FROM action_audit_log ORDER BY rowid",
        )[-1][:3] == ("telegram_send_message", "allowed", "uncertain")
        audit_text: str = str(
            read_database_rows(
                connectors_dir=connected_account.connectors_dir,
                query="SELECT summary_redacted FROM action_audit_log ORDER BY rowid",
            )
        )
        assert '"temporary_message_id"' in audit_text
        session_key: str = str(
            read_database_rows(
                connectors_dir=connected_account.connectors_dir,
                query="SELECT session_key FROM provider_credentials",
            )[0][0]
        )
        derived_database_key: str = TdlibSessionKeyCodec.encode_tdlib_db_key_base64(session_key=session_key)
        for secret_value in (
            API_HASH,
            session_key,
            derived_database_key,
            "+15550001234",
            "24680",
            "correct horse battery",
        ):
            assert secret_value not in str(tool_message.content)
            assert secret_value not in audit_text
            assert secret_value not in caplog.text


@pytest.mark.xfail(
    strict=True,
    reason="Uncertain Telegram send has no no-resend verification hint; owner src/connectors/adapters/telegram_tdlib/client.py:123-145",
)
async def test_agent_tool_uncertain_send_warns_not_to_resend(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """WHEN TDLib cannot confirm delivery, THEN the model receives an instruction not to blindly resend."""
    async with asyncio.timeout(30.0):
        connected_account.account.send_outcome = "pending_forever"
        await connected_account.service.set_policy(
            connector_id="telegram_tdlib",
            action_id="telegram_send_message",
            mode=ActionPolicyMode.ALLOW,
        )
        telegram_tools = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=ConfirmationGateHolder()
        )
        telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
        tool_message: ToolMessage = await invoke_tool(
            tool=telegram_tools_by_name["telegram_send_message"],
            tool_call_id="telegram-uncertain-send-guidance",
            arguments={"chat_id": 102, "text": "possibly delivered"},
        )
        assert tool_message.status == "error"
        assert "Do not blindly resend" in str(tool_message.content)


async def test_admission_racing_teardown_returns_stale_authorization_without_opening_tdlib(
    *, tmp_path: Path
) -> None:
    """WHEN teardown wins the session-open race, THEN the tool returns stale and never creates a TDLib client."""
    async with asyncio.timeout(45.0):
        connectors_dir: Path = tmp_path / "connectors"
        transport: FakeTdlibTransport = FakeTdlibTransport(
            account=FakeTelegramAccount(chat_titles_by_list={"main": list(_CHAT_TITLES)})
        )
        session_lock_manager: PausingTelegramSessionLockManager = PausingTelegramSessionLockManager(
            locks_dir=connectors_dir / "locks"
        )
        telegram_adapter: TelegramTdlibConnectorAdapter = TelegramTdlibConnectorAdapter(
            transport=transport,
            lock_manager=session_lock_manager,
            sessions_root=connectors_dir / "sessions" / "telegram",
            request_timeout_seconds=0.5,
            close_timeout_seconds=0.3,
        )
        telegram_service: ConnectorService = build_telegram_connector_service(
            connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
        )
        connection_status: ConnectionStatusDAO = await telegram_service.connect(
            request=build_connect_request(requested_scopes=("telegram.read",)),
            callbacks=ScriptedTelegramCallbacks(),
        )
        telegram_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
            service=telegram_service, gate_holder=ConfirmationGateHolder()
        )
        telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
        client_count_before_tool: int = len(transport.created_client_ids)
        session_lock_manager.pause_connection_id = connection_status.connection_id
        tool_invocation: asyncio.Task[ToolMessage] = asyncio.create_task(
            invoke_tool(
                tool=telegram_tools_by_name["telegram_list_chats"],
                tool_call_id="telegram-admission-teardown-race",
                arguments={"limit": 1},
            )
        )
        await session_lock_manager.session_admission_reached.wait()
        teardown: asyncio.Task[object] = asyncio.create_task(
            telegram_service.disconnect(connector_id="telegram_tdlib")
        )
        teardown_result = await teardown
        session_lock_manager.release_session_admission.set()
        tool_message: ToolMessage = await tool_invocation
        assert tool_message.status == "error"
        assert "ConnectorStaleAuthorizationError" in str(tool_message.content)
        assert len(transport.created_client_ids) == client_count_before_tool
        assert read_database_rows(
            connectors_dir=connectors_dir,
            query="SELECT COUNT(*) FROM provider_connections",
        ) == [(0,)]
        assert getattr(teardown_result, "connection_deleted") is True
        assert not (connectors_dir / "sessions" / "telegram" / connection_status.connection_id).exists()
        await telegram_service.close()


async def test_agent_read_observes_runtime_revocation_without_prompt_and_marks_reauth(
    *, tmp_path: Path
) -> None:
    """WHEN TDLib revokes authorization during agent reads, THEN the tool fails safely without prompting."""
    async with asyncio.timeout(45.0):
        connectors_dir: Path = tmp_path / "connectors"
        account: FakeTelegramAccount = FakeTelegramAccount(
            chat_titles_by_list={"main": list(_CHAT_TITLES)},
            messages_by_chat_id={101: list(_MESSAGES_BY_CHAT_ID[101])},
        )

        class RevokeOnHistoryReadTransport(FakeTdlibTransport):
            """Queue an unsolicited auth revocation before the selected history response."""

            def __init__(self, *, account: FakeTelegramAccount) -> None:
                """Enable one revocation immediately before the history query response."""
                super().__init__(account=account)
                self.revoke_on_history_read: bool = True

            def send(self, *, client_id: int, request_json: str) -> None:
                """Announce WaitPhoneNumber before answering the first chat history request."""
                tdlib_request: dict[str, object] = json.loads(request_json)
                if tdlib_request.get("@type") == "getChatHistory" and self.revoke_on_history_read:
                    self.revoke_on_history_read = False
                    self.account.remotely_revoked = True
                    self.push_authorization_state(
                        client_id=client_id,
                        state_type="authorizationStateWaitPhoneNumber",
                    )
                super().send(client_id=client_id, request_json=request_json)

        transport: RevokeOnHistoryReadTransport = RevokeOnHistoryReadTransport(account=account)
        telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
            connectors_dir=connectors_dir, transport=transport, request_timeout_seconds=0.5
        )
        telegram_service: ConnectorService = build_telegram_connector_service(
            connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
        )
        telegram_callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks()
        connection_status: ConnectionStatusDAO = await telegram_service.connect(
            request=build_connect_request(requested_scopes=("telegram.read",)),
            callbacks=telegram_callbacks,
        )
        telegram_requests_after_authentication: list[str] = transport.request_types()
        telegram_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
            service=telegram_service, gate_holder=ConfirmationGateHolder()
        )
        faux_model: FauxChatModel = FauxChatModel(
            responses=[
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="telegram_list_chats", args={"limit": 1}, call_id="pre-revoke-read"
                        )
                    ]
                ),
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="telegram_get_chat_messages",
                            args={"chat_id": 101, "limit": 1},
                            call_id="revoked-history-read",
                        )
                    ]
                ),
                FauxChatModel.assistant_message(content="The Telegram session needs sign-in."),
            ]
        )
        agent: SloAgent = SloAgent(
            llm=faux_model,
            cwd=str(tmp_path),
            tools=telegram_tools,
            connector_service=telegram_service,
        )
        session: SloAgentSession = SloAgentSession(
            agent=agent, workdir=tmp_path, session_id="telegram-runtime-revocation", enable_history=False
        )
        try:
            session_events = [
                event async for event in session.invoke(text="Read chats and one history page.")
            ]
            tool_results = [event for event in session_events if event.kind == "tool_result"]
            assert [event.tool_call_id for event in tool_results] == [
                "pre-revoke-read",
                "revoked-history-read",
            ]
            assert "Alpha" in str(tool_results[0].content)
            assert "ConnectorReauthRequiredError" in str(tool_results[1].content)
            assert "phone_number" not in str(tool_results[1].content)
            assert (
                "setAuthenticationPhoneNumber"
                not in transport.request_types()[len(telegram_requests_after_authentication) :]
            )
            connection_rows = read_database_rows(
                connectors_dir=connectors_dir,
                query=(
                    "SELECT status FROM provider_connections "
                    f"WHERE connection_id = '{connection_status.connection_id}'"
                ),
            )
            assert connection_rows == [("reauth_required",)]
            assert read_database_rows(
                connectors_dir=connectors_dir,
                query="SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid",
            ) == [
                ("telegram_list_chats", "allowed", "succeeded"),
                ("telegram_get_chat_messages", "allowed", "failed"),
            ]
            assert telegram_callbacks.prompted_field_names == [
                "phone_number",
                "auth_code",
                "two_factor_password",
            ]
        finally:
            await session.close_agent_resources()
            await telegram_service.close()


async def test_agent_tool_reopens_warm_tdlib_client_after_credential_version_and_key_change(
    *, connected_account: ConnectedTelegramAccount
) -> None:
    """WHEN a committed Telegram credential generation advances, THEN the next agent call reopens with its key."""
    async with asyncio.timeout(30.0):
        telegram_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=ConfirmationGateHolder()
        )
        telegram_tools_by_name: dict[str, BaseTool] = {tool.name: tool for tool in telegram_tools}
        faux_model: FauxChatModel = FauxChatModel(
            responses=[
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="telegram_list_chats", args={"limit": 1}, call_id="credential-v1"
                        )
                    ]
                ),
                FauxChatModel.assistant_message(content="First credential read complete."),
                FauxChatModel.assistant_message(
                    tool_calls=[
                        FauxChatModel.tool_call_dict(
                            name="telegram_list_chats", args={"limit": 1}, call_id="credential-v2"
                        )
                    ]
                ),
                FauxChatModel.assistant_message(content="Second credential read complete."),
            ]
        )
        agent: SloAgent = SloAgent(
            llm=faux_model,
            cwd=str(connected_account.connectors_dir.parent),
            tools=telegram_tools,
            connector_service=connected_account.service,
        )
        session: SloAgentSession = SloAgentSession(
            agent=agent,
            workdir=connected_account.connectors_dir.parent,
            session_id="telegram-credential-generation",
            enable_history=False,
        )
        try:
            first_events = [event async for event in session.invoke(text="Read with credential one.")]
            first_tool_message = next(event for event in first_events if event.kind == "tool_result")
            assert first_tool_message.tool_call_id == "credential-v1"
            first_client_id: int = connected_account.transport.created_client_ids[-1]
            session_key: str = "a" * 64
            derived_database_key: str = TdlibSessionKeyCodec.encode_tdlib_db_key_base64(
                session_key=session_key
            )
            connection = sqlite3.connect(connected_account.connectors_dir / "connectors.db")
            try:
                connection.execute(
                    "UPDATE provider_connections SET credential_version = credential_version + 1 "
                    "WHERE connection_id = ?",
                    (connected_account.connection_id,),
                )
                connection.execute(
                    "UPDATE provider_credentials SET credential_version = credential_version + 1, "
                    "session_key = ? WHERE connection_id = ?",
                    (session_key, connected_account.connection_id),
                )
                connection.commit()
            finally:
                connection.close()
            database_key_digest: str = hashlib.sha256(derived_database_key.encode("ascii")).hexdigest()
            key_marker_path: Path = (
                connected_account.connectors_dir
                / "sessions"
                / "telegram"
                / connected_account.connection_id
                / "db"
                / "fake_td.key"
            )
            key_marker_path.write_text(database_key_digest, encoding="utf-8")

            second_events = [event async for event in session.invoke(text="Read with credential two.")]
            second_tool_message = next(event for event in second_events if event.kind == "tool_result")
            assert second_tool_message.tool_call_id == "credential-v2"
            assert len(connected_account.transport.created_client_ids) == 3
            second_client_id: int = connected_account.transport.created_client_ids[-1]
            assert second_client_id != first_client_id
            assert connected_account.transport.request_types(client_id=first_client_id)[-1] == "close"
            second_client_requests = [
                request
                for request in connected_account.transport.requests
                if request["@client_id"] == second_client_id
            ]
            key_requests = [
                request
                for request in second_client_requests
                if request["@type"] == "checkDatabaseEncryptionKey"
            ]
            assert len(key_requests) == 1
            assert key_requests[0]["encryption_key"] == derived_database_key
        finally:
            await session.close_agent_resources()
            await connected_account.service.close()


async def test_agent_tool_history_pagination_is_exclusive_and_terminates_after_three_pages(
    *, connected_account: ConnectedTelegramAccount
) -> None:
    """WHEN the agent follows three limit-one history cursors, THEN messages are unique and the final cursor ends."""
    async with asyncio.timeout(30.0):
        telegram_tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
            service=connected_account.service, gate_holder=ConfirmationGateHolder()
        )
        faux_model: FauxChatModel = FauxChatModel(
            responses=[
                *[
                    FauxChatModel.assistant_message(
                        tool_calls=[
                            FauxChatModel.tool_call_dict(
                                name="telegram_get_chat_messages",
                                args={"chat_id": 101, "limit": 1, "from_message_id": from_message_id},
                                call_id=f"history-page-{page_number}",
                            )
                        ]
                    )
                    for page_number, from_message_id in enumerate((0, 10, 9, 8), start=1)
                ],
                FauxChatModel.assistant_message(content="History pagination complete."),
            ]
        )
        agent: SloAgent = SloAgent(
            llm=faux_model, cwd=str(connected_account.connectors_dir.parent), tools=telegram_tools
        )
        session: SloAgentSession = SloAgentSession(
            agent=agent,
            workdir=connected_account.connectors_dir.parent,
            session_id="telegram-history-pagination",
            enable_history=False,
        )
        try:
            session_events = [event async for event in session.invoke(text="Read three history pages.")]
            tool_results = [event for event in session_events if event.kind == "tool_result"]
            assert len(tool_results) == 4
            page_results = [json.loads(str(tool_result.content))["data"] for tool_result in tool_results]
            page_message_ids = [
                page_result["messages"][0]["message_id"] if page_result["messages"] else None
                for page_result in page_results
            ]
            page_cursors = [page_result["next_from_message_id"] for page_result in page_results]
            assert page_message_ids == [10, 9, 8, None]
            assert page_cursors == [10, 9, 8, None]
            history_requests = [
                request
                for request in connected_account.transport.requests
                if request["@type"] == "getChatHistory"
            ]
            assert [request["from_message_id"] for request in history_requests] == [0, 10, 9, 8, 7]
        finally:
            await session.close_agent_resources()
            await connected_account.service.close()


async def test_cold_warm_list_chats_exclusive_pagination_and_mode_strict_search(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """Load chats boundedly, treat 404 as exhausted, and page history and searches without gaps or repeats."""
    connected_account.account.load_chats_page_size = 0
    ceiling_result: ConnectorActionResultDAO = await connected_account.read(
        action_id="telegram_list_chats", arguments={"limit": 3}
    )
    assert ceiling_result.data == {"chat_list": "main", "chats": [], "partial": True, "exhausted": False}
    assert ceiling_result.warnings == (PARTIAL_CHAT_LIST_WARNING,)
    assert connected_account.count_requests(request_type="loadChats") == 20

    connected_account.account.load_chats_page_size = 2
    cold_result: ConnectorActionResultDAO = await connected_account.read(
        action_id="telegram_list_chats", arguments={"limit": 3}
    )
    assert _chat_ids(action_result=cold_result) == [101, 102, 103]
    assert (cold_result.data["partial"], cold_result.data["exhausted"]) == (False, False)
    assert (
        _list_result_items(action_result=cold_result, field_name="chats")[0]["last_message_preview"]
        == "ten news"
    )

    search_result: ConnectorActionResultDAO = await connected_account.read(
        action_id="telegram_search_chats", arguments={"query": "beta", "limit": 5}
    )
    assert _chat_ids(action_result=search_result) == [102, 105]
    assert connected_account.count_requests(request_type="searchChatsOnServer") == 1

    for _warm_call in range(2):
        warm_result: ConnectorActionResultDAO = await connected_account.read(
            action_id="telegram_list_chats", arguments={"limit": 10}
        )
        assert len(_chat_ids(action_result=warm_result)) == 5
        assert warm_result.data["exhausted"] is True
    empty_result: ConnectorActionResultDAO = await connected_account.read(
        action_id="telegram_list_chats", arguments={"chat_list": "archive"}
    )
    assert (empty_result.data["chats"], empty_result.data["exhausted"]) == ([], True)

    connected_account.account.history_batch_size = 1
    paged_message_ids: list[int] = []
    from_message_id: Optional[int] = 0
    while from_message_id is not None:
        history_page: ConnectorActionResultDAO = await connected_account.read(
            action_id="telegram_get_chat_messages",
            arguments={"chat_id": 101, "limit": 1, "from_message_id": from_message_id},
        )
        paged_message_ids += _message_ids(action_result=history_page)
        next_from_message_id: object = history_page.data["next_from_message_id"]
        from_message_id = next_from_message_id if isinstance(next_from_message_id, int) else None
    assert paged_message_ids == [10, 9, 8]
    connected_account.account.history_batch_size = 100
    deleted_anchor_page: ConnectorActionResultDAO = await connected_account.read(
        action_id="telegram_get_chat_messages", arguments={"chat_id": 102, "limit": 1, "from_message_id": 19}
    )
    assert _message_ids(action_result=deleted_anchor_page) == [18]

    chat_search_page: ConnectorActionResultDAO = await connected_account.read(
        action_id="telegram_search_messages", arguments={"query": "news", "chat_id": 101, "limit": 1}
    )
    assert _message_ids(action_result=chat_search_page) == [10]
    assert chat_search_page.data["next_from_message_id"] == 10
    assert chat_search_page.data["next_offset_date"] is None
    next_chat_search_page: ConnectorActionResultDAO = await connected_account.read(
        action_id="telegram_search_messages",
        arguments={"query": "news", "chat_id": 101, "limit": 1, "from_message_id": 10},
    )
    assert _message_ids(action_result=next_chat_search_page) == [8]

    global_message_ids: list[int] = []
    global_cursor: dict[str, object] = {}
    for _global_page in range(4):
        global_page: ConnectorActionResultDAO = await connected_account.read(
            action_id="telegram_search_messages", arguments={"query": "news", "limit": 1, **global_cursor}
        )
        global_message_ids += _message_ids(action_result=global_page)
        assert global_page.data["next_from_message_id"] is None
        if global_page.data["next_offset_date"] is None:
            break
        global_cursor = {
            "offset_date": global_page.data["next_offset_date"],
            "offset_chat_id": global_page.data["next_offset_chat_id"],
            "offset_message_id": global_page.data["next_offset_message_id"],
        }
    assert global_message_ids == [20, 10, 8]

    request_count_before_rejection: int = len(connected_account.transport.requests)
    for irrelevant_cursor_arguments in (
        {"query": "news", "chat_id": 101, "offset_date": 5},
        {"query": "news", "from_message_id": 10},
    ):
        with pytest.raises(ConnectorConfigError) as cursor_error:
            await connected_account.read(
                action_id="telegram_search_messages", arguments=irrelevant_cursor_arguments
            )
        assert cursor_error.value.error_code == "invalid_action_arguments"
    assert len(connected_account.transport.requests) == request_count_before_rejection


async def test_action_schemas_argument_validation_and_read_confirm_preparation(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """Expose six generated schemas, reject bad arguments before TDLib, and execute a prepared READ."""
    action_specs = connected_account.telegram_adapter.actions()
    argument_models: dict[str, type[BaseModel]] = {
        "telegram_list_chats": TelegramListChatsArgsDAO,
        "telegram_search_chats": TelegramSearchChatsArgsDAO,
        "telegram_get_chat_messages": TelegramGetChatMessagesArgsDAO,
        "telegram_search_messages": TelegramSearchMessagesArgsDAO,
        "telegram_send_message": TelegramSendMessageArgsDAO,
        "telegram_reply_message": TelegramReplyMessageArgsDAO,
    }
    assert {action_spec.action_id: action_spec.input_json_schema for action_spec in action_specs} == {
        action_id: argument_model.model_json_schema() for action_id, argument_model in argument_models.items()
    }
    assert {action_spec.action_id: action_spec.required_scopes for action_spec in action_specs} == {
        **{action_id: ("telegram.read",) for action_id in list(argument_models)[:4]},
        "telegram_send_message": ("telegram.send",),
        "telegram_reply_message": ("telegram.send",),
    }
    assert all(not action_spec.requires_preparation_read for action_spec in action_specs)

    request_count_before_invalid: int = len(connected_account.transport.requests)
    for action_id, invalid_arguments in (
        ("telegram_list_chats", {"limit": True}),
        ("telegram_get_chat_messages", {"chat_id": 2**53}),
        ("telegram_search_chats", {"query": "  "}),
    ):
        with pytest.raises(ConnectorConfigError):
            await connected_account.read(action_id=action_id, arguments=invalid_arguments)
    with pytest.raises(ConnectorConfigError):
        await connected_account.prepare(
            action_id="telegram_send_message", arguments={"chat_id": 1, "text": " "}
        )
    with pytest.raises(UnknownConnectorActionError):
        await connected_account.read(action_id="telegram_delete_chat", arguments={})

    prepared_list_chats: PreparedActionDAO = await connected_account.prepare(
        action_id="telegram_list_chats", arguments={"limit": 2}
    )
    assert len(connected_account.transport.requests) == request_count_before_invalid
    assert [field.label for field in prepared_list_chats.confirmation_preview.target_fields] == [
        "Chat List",
        "Limit",
    ]
    context: ConnectorExecutionContextDAO = await connected_account.find_context()
    prepared_result: ConnectorActionResultDAO = await connected_account.telegram_adapter.execute(
        context=context, action_id="telegram_list_chats", arguments=None, prepared_action=prepared_list_chats
    )
    assert _chat_ids(action_result=prepared_result) == [101, 102]
    with pytest.raises(ConnectorConfigError) as conflicting_error:
        await connected_account.telegram_adapter.execute(
            context=context,
            action_id="telegram_list_chats",
            arguments={"limit": 2},
            prepared_action=prepared_list_chats,
        )
    assert conflicting_error.value.error_code == "conflicting_raw_arguments_with_prepared_action"
    with pytest.raises(ConnectorConfigError) as mutating_error:
        await connected_account.telegram_adapter.execute(
            context=context, action_id="telegram_send_message", arguments={"chat_id": 101, "text": "hi"}
        )
    assert mutating_error.value.error_code == "prepared_action_required_for_mutating_action"
    with pytest.raises(ConnectorConfigError) as mismatch_error:
        await connected_account.telegram_adapter.execute(
            context=context, action_id="telegram_search_chats", prepared_action=prepared_list_chats
        )
    assert mismatch_error.value.error_code == "prepared_action_mismatch"


async def test_send_reply_lifecycle_uncertainty_auth_loss_cancel_and_late_updates(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """Report only final server ids as sent; keep uncertainty with reconciliation ids and never retry."""
    reply_arguments: dict[str, object] = {"chat_id": 101, "reply_to_message_id": 9, "text": "On my way"}
    prepared_reply: PreparedActionDAO = await connected_account.prepare(
        action_id="telegram_reply_message", arguments=reply_arguments
    )
    assert prepared_reply.confirmation_preview.content_sections[0].content == "On my way"
    assert prepared_reply.audit_summary_redacted == "Reply in Telegram chat 101 to message 9"
    reply_result: ConnectorActionResultDAO = await connected_account.telegram_adapter.execute(
        context=await connected_account.find_context(),
        action_id="telegram_reply_message",
        prepared_action=prepared_reply,
    )
    sent_request: dict[str, object] = [
        tdlib_request
        for tdlib_request in connected_account.transport.requests
        if tdlib_request["@type"] == "sendMessage"
    ][-1]
    assert {
        key: value for key, value in sent_request.items() if not key.startswith("@") or key == "@type"
    } == json.loads(prepared_reply.wire_plan_json)
    assert reply_result.write_outcome == "succeeded"
    assert reply_result.data["message_id"] == 901 and reply_result.data["reply_to_message_id"] == 9
    assert reply_result.reconciliation_ids == {"chat_id": "101", "message_id": "901"}

    for send_outcome in ("early_succeeded", "immediate"):
        connected_account.account.send_outcome = send_outcome
        immediate_result: ConnectorActionResultDAO = await connected_account.send(
            action_id="telegram_send_message", arguments={"chat_id": 102, "text": "hello"}
        )
        assert immediate_result.write_outcome == "succeeded"
        assert int(str(immediate_result.data["message_id"])) < 1_000_000_000

    for send_outcome, expected_error_type, expected_error_code in (
        ("pending_then_failed", ConnectorTransportError, "tdlib_send_failed_400"),
        ("immediate_failed", ConnectorTransportError, "tdlib_send_failed_400"),
        ("rejected", ConnectorTransportError, "tdlib_send_failed_403"),
        ("malformed", ConnectorUncertainWriteError, "malformed_send_response"),
        ("unknown_state", ConnectorUncertainWriteError, "unknown_tdlib_sending_state"),
        ("pending_then_deleted", ConnectorUncertainWriteError, "tdlib_pending_message_deleted"),
        ("pending_forever", ConnectorUncertainWriteError, "tdlib_send_timeout"),
        ("no_response", ConnectorUncertainWriteError, "tdlib_send_timeout"),
    ):
        connected_account.account.send_outcome = send_outcome
        send_count_before: int = connected_account.count_requests(request_type="sendMessage")
        with pytest.raises(ConnectorTransportError) as send_error:
            await connected_account.send(
                action_id="telegram_send_message", arguments={"chat_id": 102, "text": "x"}
            )
        assert isinstance(send_error.value, expected_error_type)
        assert send_error.value.error_code == expected_error_code
        assert connected_account.count_requests(request_type="sendMessage") == send_count_before + 1
        if isinstance(send_error.value, TdlibUncertainSendError):
            assert send_error.value.reconciliation_ids["chat_id"] == "102"
            assert ("temporary_message_id" in send_error.value.reconciliation_ids) is (
                send_outcome in {"pending_then_deleted", "pending_forever"}
            )

    timed_out_temporary_id: int = (
        1_000_000_000 + connected_account.count_requests(request_type="sendMessage") - 1
    )
    connected_account.transport.push_update(
        client_id=connected_account.transport.created_client_ids[-1],
        update={
            "@type": "updateMessageSendSucceeded",
            "message": {"@type": "message", "id": 999, "chat_id": 102, "date": 1_700_000_999},
            "old_message_id": timed_out_temporary_id,
        },
    )
    connected_account.account.send_outcome = "pending_forever"
    cancelled_send: asyncio.Task[ConnectorActionResultDAO] = asyncio.create_task(
        connected_account.send(
            action_id="telegram_send_message", arguments={"chat_id": 102, "text": "cancel me"}
        )
    )
    for _poll in range(100):
        if connected_account.count_requests(request_type="sendMessage") == send_count_before + 2:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    cancelled_send.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_send

    connected_account.account.send_outcome = "pending_then_succeeded"
    after_cancel_result: ConnectorActionResultDAO = await connected_account.send(
        action_id="telegram_send_message", arguments={"chat_id": 102, "text": "still works"}
    )
    assert after_cancel_result.write_outcome == "succeeded"

    connected_account.account.send_outcome = "pending_forever"
    auth_loss_send: asyncio.Task[ConnectorActionResultDAO] = asyncio.create_task(
        connected_account.send(action_id="telegram_send_message", arguments={"chat_id": 102, "text": "lost"})
    )
    await asyncio.sleep(0.1)
    connected_account.account.remotely_revoked = True
    connected_account.transport.push_authorization_state(
        client_id=connected_account.transport.created_client_ids[-1],
        state_type="authorizationStateWaitPhoneNumber",
    )
    with pytest.raises(ConnectorUncertainWriteError) as auth_loss_error:
        await auth_loss_send
    assert auth_loss_error.value.error_code == "tdlib_auth_lost_after_send"
    with pytest.raises(ConnectorReauthRequiredError):
        await connected_account.send(
            action_id="telegram_send_message", arguments={"chat_id": 102, "text": "after"}
        )

    restarted_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connected_account.connectors_dir, transport=connected_account.transport
    )
    send_count_after_restart: int = connected_account.count_requests(request_type="sendMessage")
    await restarted_adapter.close()
    assert connected_account.count_requests(request_type="sendMessage") == send_count_after_restart


async def test_receiver_failure_after_send_is_uncertain_and_never_reports_success(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """A td_receive failure after transmission leaves the send uncertain with its known ids."""
    connected_account.account.send_outcome = "no_response"
    receiver_failure_send: asyncio.Task[ConnectorActionResultDAO] = asyncio.create_task(
        connected_account.send(action_id="telegram_send_message", arguments={"chat_id": 102, "text": "gone"})
    )
    for _poll in range(100):
        if connected_account.count_requests(request_type="sendMessage") == 1:
            break
        await asyncio.sleep(0.01)
    connected_account.transport.fail_next_receive()
    with pytest.raises(TdlibUncertainSendError) as receiver_error:
        await receiver_failure_send
    assert receiver_error.value.error_code == "tdlib_receiver_failed_after_send"
    assert receiver_error.value.reconciliation_ids == {"chat_id": "102"}


async def test_runtime_revoked_session_and_credential_version_reopen(
    connected_account: ConnectedTelegramAccount,
) -> None:
    """A revoked warm session needs reauth without prompts; a new credential version reopens the client."""
    await connected_account.read(action_id="telegram_list_chats", arguments={"limit": 1})
    first_client_id: int = connected_account.transport.created_client_ids[-1]
    _advance_committed_credential_version(connectors_dir=connected_account.connectors_dir)
    refreshed_context: ConnectorExecutionContextDAO = await connected_account.find_context()
    assert refreshed_context.credential.credential_version == 2
    await connected_account.read(action_id="telegram_list_chats", arguments={"limit": 1})
    assert connected_account.transport.request_types(client_id=first_client_id)[-1] == "close"
    second_client_id: int = connected_account.transport.created_client_ids[-1]
    assert second_client_id != first_client_id

    connected_account.account.remotely_revoked = True
    connected_account.transport.push_authorization_state(
        client_id=second_client_id, state_type="authorizationStateWaitPhoneNumber"
    )
    await asyncio.sleep(0.05)
    with pytest.raises(ConnectorReauthRequiredError):
        await connected_account.read(action_id="telegram_list_chats", arguments={"limit": 1})
    assert connected_account.transport.request_types(client_id=second_client_id)[-1] == "close"
    reopened_client_id: int = connected_account.transport.created_client_ids[-1]
    assert connected_account.transport.request_types(client_id=reopened_client_id)[-1] == "close"
    assert "setAuthenticationPhoneNumber" not in connected_account.transport.request_types(
        client_id=reopened_client_id
    )
