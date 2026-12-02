"""Real connector journeys for Telegram Bot API identity, tools and security boundaries."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Optional

import httpx
import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool
from pydantic import ValidationError

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.connectors.adapters.telegram_bot.adapter import (
    CONNECTOR_ID,
    READ_ACTION,
    RECONCILIATION_GUIDANCE,
    REPLY_ACTION,
    SEND_ACTION,
    TelegramBotConnectorAdapter,
)
from src.connectors.adapters.telegram_bot.client import (
    TelegramBotAPIClient,
    TelegramBotUncertainWriteError,
)
from src.connectors.adapters.telegram_bot.dao import TelegramGetChatDataDAO, TelegramGetChatInputDAO
from src.connectors.dao import (
    ConnectRequestDAO,
    ConnectorActionResultDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorConfirmationDeniedError,
    ConnectorReauthRequiredError,
)
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConfirmationGateHolder,
    ConnectorConfirmationGate,
)
from src.connectors.registry import ConnectorRegistry
from src.connectors.service import ConnectorActionRequestDAO
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from tests.connectors.telegram_bot._bot_service import (
    SyntheticTelegramBotAPI,
    build_bot_connector_service,
    build_connect_request,
    build_synthetic_bot_http_transport,
    read_bot_audit_rows,
)

SYNTHETIC_BOT_TOKEN: str = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


class HangingTelegramBotTransport(httpx.AsyncBaseTransport):
    """Signal once sendMessage reaches HTTP, then retain the request until cancellation."""

    def __init__(self, *, request_started: asyncio.Event) -> None:
        """Retain the test-owned signal and initialize the request counter."""
        self._request_started: asyncio.Event = request_started
        self.request_count: int = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Acknowledge getMe and suspend sendMessage after dispatch until cancelled."""
        if request.url.path.endswith("/getMe"):
            return httpx.Response(
                status_code=200,
                json={
                    "ok": True,
                    "result": {
                        "id": 123456789,
                        "is_bot": True,
                        "first_name": "Synthetic Bot",
                        "username": "example_slo_bot",
                    },
                },
            )
        self.request_count += 1
        self._request_started.set()
        await asyncio.Future()
        raise AssertionError("The synthetic Bot API request should only terminate by cancellation")


class ScriptedBotCallbacks:
    """Supply one synthetic token through the normal secret callback boundary."""

    def __init__(self, *, bot_token: str = SYNTHETIC_BOT_TOKEN) -> None:
        """Retain one synthetic Bot token for this auth call."""
        self._bot_token: str = bot_token
        self.prompt_labels: list[str] = []
        self.prompt_field_names: list[str] = []

    async def present_authorization(self, *, presentation: object, is_graphical_host: bool) -> None:
        """Reject OAuth presentation on a Bot API token connector."""
        raise AssertionError("Telegram Bot authentication does not use OAuth")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Return the synthetic API token through the masked-secret callback."""
        self.prompt_labels.append(prompt_label)
        self.prompt_field_names.append(field_name)
        return self._bot_token

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Reject ordinary text prompts that Bot API authentication must not use."""
        raise AssertionError("Telegram Bot authentication must request a secret token")

    async def wait_for_manual_response(self) -> str:
        """Reject OAuth redirect waits on a Bot API token connector."""
        raise AssertionError("Telegram Bot authentication does not use an OAuth redirect")


class AllowingBotGate(ConnectorConfirmationGate):
    """Approve exact single-use confirmation payloads for agent journey tests."""

    def __init__(self) -> None:
        """Initialize one retained, observable confirmation request list."""
        self.requests: list[ActionConfirmationRequestDAO] = []

    @property
    def is_interactive(self) -> bool:
        """Expose the test gate as an available interactive confirmation boundary."""
        return True

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Approve the exact submitted identifiers, fingerprint, and prepared payload."""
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
        """Leave no asynchronous confirmation work in this immediate test gate."""
        del reason

    async def close(self) -> None:
        """Release no resources because approval completes synchronously."""
        return None


class ProviderObservingBotGate(AllowingBotGate):
    """Approve like AllowingBotGate while recording provider calls already made at approval time."""

    def __init__(self, *, synthetic_bot_api: SyntheticTelegramBotAPI) -> None:
        """Retain the third-party fake whose method log proves zero pre-approval provider IO."""
        super().__init__()
        self._synthetic_bot_api: SyntheticTelegramBotAPI = synthetic_bot_api
        self.provider_methods_at_approval: list[list[str]] = []

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Snapshot provider methods before approving the exact prepared payload."""
        self.provider_methods_at_approval.append(list(self._synthetic_bot_api.methods))
        return await super().request_approval(request=request)


class DenyingBotGate(ConnectorConfirmationGate):
    """Deny connector writes while recording the exact preview presented."""

    def __init__(self) -> None:
        """Initialize one retained request list for negative confirmation assertions."""
        self.requests: list[ActionConfirmationRequestDAO] = []

    @property
    def is_interactive(self) -> bool:
        """Declare the deny gate interactive so denial follows the user's decision path."""
        return True

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Return a correctly correlated user-denied result."""
        self.requests.append(request)
        return ApprovalResultDAO(
            confirmation_id=request.confirmation_id,
            tool_call_id=request.tool_call_id,
            payload_sha256=request.payload_sha256,
            authorization_fingerprint=request.authorization_fingerprint,
            approved=False,
            decision_reason="user_denied",
        )

    async def cancel_all(self, *, reason: str) -> None:
        """Leave no asynchronous confirmation work in this immediate test gate."""
        del reason

    async def close(self) -> None:
        """Release no resources because denial completes synchronously."""
        return None


@pytest.fixture
def synthetic_bot_api() -> SyntheticTelegramBotAPI:
    """Supply a strict in-memory implementation of Telegram's three supported Bot API methods."""
    return SyntheticTelegramBotAPI(bot_id=123456789, username="example_slo_bot")


@pytest.fixture
def bot_http_transport(synthetic_bot_api: SyntheticTelegramBotAPI) -> httpx.MockTransport:
    """Mock only Telegram's third-party HTTPS API at the existing HTTP transport boundary."""
    return build_synthetic_bot_http_transport(synthetic_bot_api=synthetic_bot_api)


@pytest.mark.asyncio
async def test_telegram_bot_auth_validates_and_persists_private_token_without_scope_claim(
    tmp_path: Path,
) -> None:
    """Validate getMe, isolate Bot identity and persist only its token in private connector SQLite."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(
        bot_id=123456789, username="example_slo_bot"
    )
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        http_transport=http_transport,
    )
    callbacks: ScriptedBotCallbacks = ScriptedBotCallbacks()
    try:
        connection_status = await connector_service.connect(
            request=build_connect_request(), callbacks=callbacks
        )
        assert connection_status.connector_id == "telegram_bot"
        assert connection_status.provider_key == "telegram_bot"
        assert connection_status.account_label == "@example_slo_bot"
        assert connection_status.granted_scopes == ()
        assert callbacks.prompt_field_names == ["api_token"]
        assert callbacks.prompt_labels == ["Telegram Bot API token from BotFather"]
        assert synthetic_bot_api.methods == ["getMe"]
        assert synthetic_bot_api.seen_tokens == [SYNTHETIC_BOT_TOKEN]
        assert not (connectors_dir / "sessions" / "telegram_bot").exists()
        with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
            connection_row = database_connection.execute(
                "SELECT connector_id FROM connector_bindings"
            ).fetchone()
            provider_row = database_connection.execute(
                "SELECT provider_key, auth_method, granted_scopes_json FROM provider_connections"
            ).fetchone()
            credential_row = database_connection.execute(
                "SELECT access_token, refresh_token, session_key FROM provider_credentials"
            ).fetchone()
        assert connection_row == ("telegram_bot",)
        assert provider_row == ("telegram_bot", "api_token", "[]")
        assert credential_row == (SYNTHETIC_BOT_TOKEN, None, None)
        assert SYNTHETIC_BOT_TOKEN not in repr(connection_status)
    finally:
        await connector_service.close()


@pytest.mark.asyncio
async def test_telegram_bot_auth_rejects_non_bot_identity_and_bad_tokens_before_persistence(
    tmp_path: Path,
) -> None:
    """Reject bot-id errors and malformed/non-bot responses without storing credentials."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789, username="")
    synthetic_bot_api.next_get_me_is_bot = False
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir, registry=ConnectorRegistry(), http_transport=http_transport
    )
    try:
        with pytest.raises(ConnectorAuthError, match="telegram_bot_identity_invalid"):
            await connector_service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
        with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
            assert database_connection.execute("SELECT COUNT(*) FROM provider_connections").fetchone() == (0,)
        synthetic_bot_api.next_get_me_is_bot = True
        with pytest.raises(ConnectorConfigError, match="invalid_telegram_bot_token"):
            await connector_service.connect(
                request=build_connect_request(),
                callbacks=ScriptedBotCallbacks(bot_token="not-a-token-secret-value"),
            )
        with pytest.raises(ConnectorConfigError, match="telegram_bot_scopes_unsupported"):
            await connector_service.connect(
                request=ConnectRequestDAO(connector_id=CONNECTOR_ID, requested_scopes=("telegram.send",)),
                callbacks=ScriptedBotCallbacks(),
            )
        assert synthetic_bot_api.methods == ["getMe"]
        with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
            assert database_connection.execute("SELECT COUNT(*) FROM provider_credentials").fetchone() == (0,)
    finally:
        await connector_service.close()


@pytest.mark.asyncio
async def test_telegram_bot_get_chat_uses_known_identifier_and_returns_explicit_api_limits(
    tmp_path: Path,
) -> None:
    """Use the real action bridge and persistence while describing Bot API's limited chat discovery."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(
        bot_id=123456789, username="example_slo_bot"
    )
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    telegram_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_adapter,
        http_transport=http_transport,
    )
    callbacks: ScriptedBotCallbacks = ScriptedBotCallbacks()
    await connector_service.connect(request=build_connect_request(), callbacks=callbacks)
    try:
        action_result: ConnectorActionResultDAO = await connector_service.execute_action(
            request=ConnectorActionRequestDAO(
                connector_id=CONNECTOR_ID,
                action_id=READ_ACTION,
                tool_call_id="bot-read-1",
                arguments={"chat_id": "@known_group"},
            )
        )
        chat_data: TelegramGetChatDataDAO = TelegramGetChatDataDAO.model_validate(action_result.data)
        assert chat_data.chat.id == -1001234
        assert "cannot list arbitrary chats" in chat_data.capability_note
        assert synthetic_bot_api.methods == ["getMe", "getChat"]
        assert synthetic_bot_api.payloads[-1] == {"chat_id": "@known_group"}
        with pytest.raises(ValidationError):
            TelegramGetChatInputDAO(chat_id="not-a-username")
        assert not hasattr(TelegramBotConnectorAdapter, "list_chats")
        assert not hasattr(TelegramBotConnectorAdapter, "get_history")
    finally:
        await connector_service.close()


@pytest.mark.asyncio
async def test_telegram_bot_writes_require_confirmation_and_send_exact_approved_payload(
    tmp_path: Path,
) -> None:
    """Approve a frozen send through the real agent ToolExecutor and read its SQLite audit outcome."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(
        bot_id=123456789, username="example_slo_bot"
    )
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    telegram_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_adapter,
        http_transport=http_transport,
    )
    await connector_service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
    gate: ProviderObservingBotGate = ProviderObservingBotGate(synthetic_bot_api=synthetic_bot_api)
    gate_holder: ConfirmationGateHolder = ConfirmationGateHolder(gate=gate)
    tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(
        service=connector_service, gate_holder=gate_holder
    )
    assert [connector_tool.name for connector_tool in tools] == [
        "telegram_bot_telegram_get_chat",
        "telegram_bot_telegram_send_message",
        "telegram_bot_telegram_reply_message",
    ]
    send_tool: BaseTool = next(
        connector_tool for connector_tool in tools if connector_tool.name == "telegram_bot_" + SEND_ACTION
    )
    reply_tool: BaseTool = next(
        connector_tool for connector_tool in tools if connector_tool.name == "telegram_bot_" + REPLY_ACTION
    )
    agent: SloAgent = SloAgent(
        llm=FauxChatModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "telegram_bot_" + SEND_ACTION,
                            "args": {"chat_id": 1234, "text": "send from bot"},
                            "id": "bot-send-1",
                        },
                        {
                            "name": "telegram_bot_" + REPLY_ACTION,
                            "args": {"chat_id": 1234, "reply_to_message_id": 9, "text": "reply from bot"},
                            "id": "bot-reply-1",
                        },
                    ],
                ),
                AIMessage(content="Both Bot API writes were acknowledged."),
            ]
        ),
        cwd=str(connectors_dir.parent),
        tools=tools,
        gate_holder=gate_holder,
    )
    session: SloAgentSession = SloAgentSession(
        agent=agent,
        workdir=connectors_dir.parent,
        session_id="telegram-bot-write-journey",
        enable_history=True,
    )
    try:
        events = [event async for event in session.invoke(text="send a message and reply")]
        assert events
        assert len(gate.requests) == 2
        assert gate.provider_methods_at_approval == [["getMe"], ["getMe", "sendMessage"]]
        assert "send from bot" in gate.requests[0].preview.content_sections[0].content
        assert synthetic_bot_api.methods == ["getMe", "sendMessage", "sendMessage"]
        assert synthetic_bot_api.payloads[-2] == {"chat_id": 1234, "text": "send from bot"}
        assert synthetic_bot_api.payloads[-1] == {
            "chat_id": 1234,
            "reply_parameters": {"message_id": 9},
            "text": "reply from bot",
        }
        audit_rows = read_bot_audit_rows(connectors_dir=connectors_dir)
        assert [(audit_row["action_id"], audit_row["outcome"]) for audit_row in audit_rows] == [
            (SEND_ACTION, "succeeded"),
            (REPLY_ACTION, "succeeded"),
        ]
    finally:
        await session.close_agent_resources()
        await connector_service.close()


@pytest.mark.asyncio
async def test_telegram_bot_denial_and_headless_confirmation_send_no_message(
    tmp_path: Path,
) -> None:
    """Audit interactive denial and default headless denial with zero provider writes."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789)
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    telegram_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_adapter,
        http_transport=http_transport,
    )
    await connector_service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
    denying_gate: DenyingBotGate = DenyingBotGate()
    try:
        with pytest.raises(ConnectorConfirmationDeniedError, match="confirmation_denied_or_mismatched"):
            await connector_service.execute_action(
                request=_build_action_request(
                    action_id=SEND_ACTION, arguments={"chat_id": 123, "text": "no send"}
                ),
                gate_holder=ConfirmationGateHolder(gate=denying_gate),
            )
        with pytest.raises(ConnectorConfirmationDeniedError, match="confirmation_unavailable_headless"):
            await connector_service.execute_action(
                request=_build_action_request(
                    action_id=SEND_ACTION, arguments={"chat_id": 123, "text": "headless"}
                ),
                gate_holder=None,
            )
        assert synthetic_bot_api.methods == ["getMe"]
        assert len(denying_gate.requests) == 1
        assert [audit_row["outcome"] for audit_row in read_bot_audit_rows(connectors_dir=connectors_dir)] == [
            "blocked",
            "blocked",
        ]
    finally:
        await connector_service.close()


@pytest.mark.asyncio
async def test_telegram_bot_token_rejection_marks_connection_for_reauthentication(
    tmp_path: Path,
) -> None:
    """Map getMe HTTP 401 during API_TOKEN refresh to persisted reauthentication state."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(
        bot_id=123456789, username="example_slo_bot"
    )
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    telegram_bot_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_bot_adapter,
        http_transport=http_transport,
    )
    await connector_service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
    synthetic_bot_api.next_get_me_status = 401
    try:
        with pytest.raises(ConnectorReauthRequiredError, match="telegram_bot_token_rejected"):
            await connector_service.refresh(connector_id=CONNECTOR_ID)
        with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
            assert database_connection.execute(
                "SELECT status, last_error_code FROM provider_connections"
            ).fetchone() == ("reauth_required", "invalid_grant")
    finally:
        await connector_service.close()


@pytest.mark.asyncio
async def test_telegram_bot_cancelled_send_keeps_reconciliation_context_and_uncertain_audit(
    tmp_path: Path,
) -> None:
    """Audit cancellation after the request reaches HTTP as uncertain without replaying it."""
    connectors_dir: Path = tmp_path / "connectors"
    request_started: asyncio.Event = asyncio.Event()
    http_transport: HangingTelegramBotTransport = HangingTelegramBotTransport(request_started=request_started)
    telegram_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_adapter,
        http_transport=http_transport,
    )
    await connector_service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
    gate: AllowingBotGate = AllowingBotGate()
    send_task: asyncio.Task[ConnectorActionResultDAO] = asyncio.create_task(
        connector_service.execute_action(
            request=_build_action_request(
                action_id=SEND_ACTION,
                arguments={"chat_id": 4321, "text": "send once only"},
            ),
            gate_holder=ConfirmationGateHolder(gate=gate),
        )
    )
    try:
        await asyncio.wait_for(request_started.wait(), timeout=3.0)
        send_task.cancel()
        with pytest.raises(asyncio.CancelledError) as cancelled_send:
            await send_task
        assert http_transport.request_count == 1
        assert str(cancelled_send.value) == ""
        audit_rows = read_bot_audit_rows(connectors_dir=connectors_dir)
        assert audit_rows[-1]["outcome"] == "uncertain"
        assert '"chat_id":"4321"' in audit_rows[-1]["summary_redacted"]
    finally:
        if not send_task.done():
            send_task.cancel()
            await asyncio.gather(send_task, return_exceptions=True)
        await connector_service.close()


async def test_telegram_bot_remote_revoke_is_reported_as_unavailable_then_local_state_is_removed(
    tmp_path: Path,
) -> None:
    """Return remote_revoked false and a safe BotFather hint when local Bot cleanup is complete."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(
        bot_id=123456789, username="example_slo_bot"
    )
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    telegram_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_adapter,
        http_transport=http_transport,
    )
    await connector_service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
    try:
        disconnect_result = await connector_service.disconnect(connector_id=CONNECTOR_ID, revoke_remote=True)
        assert disconnect_result.local_cleanup_completed is True
        assert disconnect_result.connection_deleted is True
        assert disconnect_result.remote_revoked is False
        assert disconnect_result.warnings == ("telegram_bot_remote_revoke_unsupported",)
        assert synthetic_bot_api.methods == ["getMe"]
        with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
            assert database_connection.execute("SELECT COUNT(*) FROM provider_connections").fetchone() == (0,)
            assert database_connection.execute("SELECT COUNT(*) FROM provider_credentials").fetchone() == (0,)
    finally:
        await connector_service.close()


async def test_telegram_bot_uncertain_send_is_audited_and_never_replayed(
    tmp_path: Path,
) -> None:
    """Preserve chat reconciliation ids and uncertain audit when send acknowledgement disappears."""
    connectors_dir: Path = tmp_path / "connectors"
    synthetic_bot_api: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789)
    synthetic_bot_api.next_send_timeout_after_accept = True
    http_transport: httpx.MockTransport = build_synthetic_bot_http_transport(
        synthetic_bot_api=synthetic_bot_api
    )
    telegram_adapter: TelegramBotConnectorAdapter = TelegramBotConnectorAdapter(
        client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
    )
    connector_service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir,
        registry=ConnectorRegistry(),
        telegram_adapter=telegram_adapter,
        http_transport=http_transport,
    )
    await connector_service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
    gate: AllowingBotGate = AllowingBotGate()
    try:
        with pytest.raises(TelegramBotUncertainWriteError) as uncertain_error:
            await connector_service.execute_action(
                request=_build_action_request(
                    action_id=SEND_ACTION, arguments={"chat_id": 123, "text": "maybe sent"}
                ),
                gate_holder=ConfirmationGateHolder(gate=gate),
            )
        assert uncertain_error.value.reconciliation_ids == {"chat_id": "123"}
        assert uncertain_error.value.verification_hint == RECONCILIATION_GUIDANCE
        assert synthetic_bot_api.methods.count("sendMessage") == 1
        audit_rows = read_bot_audit_rows(connectors_dir=connectors_dir)
        assert audit_rows[-1]["outcome"] == "uncertain"
        assert "chat_id" in audit_rows[-1]["summary_redacted"]
    finally:
        await connector_service.close()


def _build_action_request(*, action_id: str, arguments: dict[str, object]) -> ConnectorActionRequestDAO:
    """Construct one correlated connector action input for service journey calls."""
    from src.connectors.service import ConnectorActionRequestDAO

    return ConnectorActionRequestDAO(
        connector_id=CONNECTOR_ID,
        action_id=action_id,
        tool_call_id=f"call-{action_id}",
        arguments=arguments,
    )


@pytest.mark.asyncio
async def test_known_chat_read_with_confirm_policy_prepares_without_provider_io(tmp_path: Path) -> None:
    """A confirmed read must prepare a read plan, not require a nonexistent message text."""
    from src.connectors.dao import ActionPolicyMode

    provider: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789)
    service: ConnectorService = build_bot_connector_service(
        connectors_dir=tmp_path / "connectors",
        registry=ConnectorRegistry(),
        http_transport=build_synthetic_bot_http_transport(synthetic_bot_api=provider),
    )
    try:
        await service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
        await service.set_policy(
            connector_id=CONNECTOR_ID, action_id=READ_ACTION, mode=ActionPolicyMode.CONFIRM
        )
        gate: ProviderObservingBotGate = ProviderObservingBotGate(synthetic_bot_api=provider)
        result: ConnectorActionResultDAO = await service.execute_action(
            request=_build_action_request(action_id=READ_ACTION, arguments={"chat_id": 1234}),
            gate_holder=ConfirmationGateHolder(gate=gate),
        )
        assert result.action_id == READ_ACTION
        assert len(gate.requests) == 1
        assert gate.provider_methods_at_approval == [["getMe"]]
        assert provider.methods == ["getMe", "getChat"]
    finally:
        await service.close()
