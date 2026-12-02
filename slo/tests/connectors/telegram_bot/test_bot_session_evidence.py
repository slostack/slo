"""Real session evidence for Bot API uncertain writes at the model boundary."""

from pathlib import Path
import json

import httpx
import pytest
from langchain_core.messages import AIMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.connectors.adapters.telegram_bot.adapter import RECONCILIATION_GUIDANCE, SEND_ACTION
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.registry import ConnectorRegistry
from src.connectors.service import ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from tests.connectors.telegram_bot._bot_service import (
    SYNTHETIC_BOT_TOKEN,
    SyntheticTelegramBotAPI,
    build_bot_connector_service,
    build_connect_request,
    build_synthetic_bot_http_transport,
    read_bot_audit_rows,
)
from tests.connectors.telegram_bot.test_bot_adapter import AllowingBotGate, ScriptedBotCallbacks


@pytest.mark.asyncio
async def test_session_uncertain_send_returns_safe_recovery_without_replay(tmp_path: Path) -> None:
    """Lose the HTTP acknowledgement, expose safe recovery and persist exactly one uncertain write."""
    connectors_dir: Path = tmp_path / "connectors"
    provider: SyntheticTelegramBotAPI = SyntheticTelegramBotAPI(bot_id=123456789)
    provider.next_send_timeout_after_accept = True
    transport: httpx.MockTransport = build_synthetic_bot_http_transport(synthetic_bot_api=provider)
    service: ConnectorService = build_bot_connector_service(
        connectors_dir=connectors_dir, registry=ConnectorRegistry(), http_transport=transport
    )
    await service.connect(request=build_connect_request(), callbacks=ScriptedBotCallbacks())
    gate: AllowingBotGate = AllowingBotGate()
    holder: ConfirmationGateHolder = ConfirmationGateHolder(gate=gate)
    agent: SloAgent = SloAgent(
        llm=FauxChatModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "telegram_bot_" + SEND_ACTION,
                            "args": {"chat_id": 123, "text": "maybe delivered"},
                            "id": "uncertain-bot-send",
                        }
                    ],
                ),
                AIMessage(content="Verify in Telegram before considering another send."),
            ]
        ),
        cwd=str(tmp_path),
        tools=ConnectorToolFactory.build_active_tools(service=service, gate_holder=holder),
        gate_holder=holder,
    )
    session: SloAgentSession = SloAgentSession(
        agent=agent,
        workdir=tmp_path,
        session_id="bot-uncertain-evidence",
        enable_history=True,
    )
    try:
        events: list[AgentStreamEventDAO] = [event async for event in session.invoke(text="Send once")]
        results: list[AgentStreamEventDAO] = [event for event in events if event.kind == "tool_result"]
        assert len(results) == 1
        assert results[0].tool_call_id == "uncertain-bot-send"
        content: str = results[0].content or ""
        recovery: dict[str, object] = json.loads(content[content.index("{") :])
        assert recovery["outcome_uncertain"] is True
        assert recovery["reconciliation_ids"] == {"chat_id": "123"}
        assert recovery["verification_hint"] == RECONCILIATION_GUIDANCE
        assert SYNTHETIC_BOT_TOKEN not in content
        assert "maybe delivered" not in content
        assert "provider timed out after acceptance" not in content
        assert [event.kind for event in events if event.is_terminal] == ["run_completed"]
        assert provider.methods == ["getMe", "sendMessage"]
        assert len(gate.requests) == 1
        audit_rows = read_bot_audit_rows(connectors_dir=connectors_dir)
        assert [(row["action_id"], row["outcome"]) for row in audit_rows] == [(SEND_ACTION, "uncertain")]
        assert '"chat_id":"123"' in audit_rows[0]["summary_redacted"]
    finally:
        await session.close_agent_resources()
        await service.close()
