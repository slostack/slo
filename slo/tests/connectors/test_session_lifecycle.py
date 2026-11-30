"""Session, standalone-agent and route wiring for connector tools over real SQLite (A11)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import patch
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool

from src.agents.base import LLMBuildResult
from src.agents.providers import FauxChatModel
from src.agents.slo_agent.graph.service import default_tools_for_model
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.slo_agent.tool_execution.service import plan_tool_batch
from src.agents.tools.bundles import create_local_tools
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_resolver import CredentialResolver
from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    ActionPolicyMode,
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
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
    PreparedActionDAO,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
    canonical_json_bytes,
)
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConfirmationGateHolder,
)
from src.connectors.protocol import AuthCallbacksProtocol
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory

_ADAPTER_REF: str = "tests.connectors.test_session_lifecycle:SessionWriteConnector"
_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"value": {"type": "string", "minLength": 1}},
    "required": ["value"],
    "additionalProperties": False,
}


class SessionWriteConnector:
    """Importable inert custom adapter whose write result echoes the frozen plan."""

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Describe the custom connector reconstructed from ``adapter_ref``."""
        return ConnectorDescriptorDAO(
            connector_id="session_write",
            display_name="Session write",
            provider_key="session_provider",
            supported_auth_methods=(ConnectorAuthMethod.API_TOKEN,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
        )

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Declare one read and one write action."""
        return (
            ConnectorActionSpecDAO(
                action_id="read_value",
                description="Read one session value.",
                action_class=ConnectorActionClass.READ,
                input_json_schema=_SCHEMA,
            ),
            ConnectorActionSpecDAO(
                action_id="write_value",
                description="Write one session value after confirmation.",
                action_class=ConnectorActionClass.MUTATING,
                input_json_schema=_SCHEMA,
            ),
        )

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Reject authentication because the journey starts from committed SQLite."""
        raise NotImplementedError

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Keep the non-expiring API token."""
        return RefreshResultDAO(credential=context.credential)

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Perform no remote revocation."""
        return None

    async def prepare_action(
        self, *, context: ConnectorExecutionContextDAO, action_id: str, arguments: Mapping[str, object]
    ) -> AdapterPreparedActionDAO:
        """Freeze the requested value into one complete preview."""
        arguments_json: str = canonical_json_bytes(value=dict(arguments)).decode("utf-8")
        headline: str = f"Write {arguments['value']}"
        return AdapterPreparedActionDAO(
            connector_id="session_write",
            action_id=action_id,
            canonical_arguments_json=arguments_json,
            wire_plan_json=arguments_json,
            confirmation_preview=ActionConfirmationPreviewDAO(
                headline=headline,
                target_fields=(),
                content_sections=(),
                total_chars=len(headline),
                total_bytes=len(headline.encode("utf-8")),
                is_oversized=len(headline) > 65_536,
            ),
            audit_summary_redacted="Session write prepared",
        )

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Return the dispatched value from raw read arguments or the frozen write plan."""
        dispatched: object = (
            json.loads(prepared_action.wire_plan_json)
            if prepared_action is not None
            else dict(arguments or {})
        )
        return ConnectorActionResultDAO(
            connector_id="session_write",
            action_id=action_id,
            summary="Session action dispatched.",
            data={"dispatched": dispatched},
        )

    async def close(self) -> None:
        """Own no clients."""
        return None


class ApprovingGate:
    """Interactive gate that approves exactly the displayed request."""

    is_interactive: bool = True

    def __init__(self) -> None:
        """Start without observed confirmation requests."""
        self.requests: list[ActionConfirmationRequestDAO] = []

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Approve the request's exact identities."""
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
        """Own no waiters."""
        return None

    async def close(self) -> None:
        """Own no resources."""
        return None


class ParkedGate:
    """Interactive gate that keeps a request pending until session teardown cancels it."""

    is_interactive: bool = True

    def __init__(self) -> None:
        """Start with no parked request."""
        self.request_parked: asyncio.Event = asyncio.Event()
        self.cancel_reasons: list[str] = []
        self._waiters: set[asyncio.Task[object]] = set()

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Park the calling task until it is cancelled."""
        waiting_task: Optional[asyncio.Task[object]] = asyncio.current_task()
        assert waiting_task is not None
        self._waiters.add(waiting_task)
        self.request_parked.set()
        try:
            await asyncio.Event().wait()
        finally:
            self._waiters.discard(waiting_task)
        raise AssertionError("parked approval cannot complete")

    async def cancel_all(self, *, reason: str) -> None:
        """Cancel and join every parked waiter."""
        self.cancel_reasons.append(reason)
        waiters: tuple[asyncio.Task[object], ...] = tuple(self._waiters)
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)

    async def close(self) -> None:
        """Cancel parked waiters on close."""
        await self.cancel_all(reason="closed")


async def _seed_session_binding(*, connectors_dir: Path) -> None:
    """Commit one connected custom binding with a CONFIRM write policy."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    await repository.open()
    try:
        await repository.commit_connection_atomic(
            connection=ProviderConnectionDAO(
                connection_id=connection_id,
                provider_key="session_provider",
                account_label="Session account",
                auth_method=ConnectorAuthMethod.API_TOKEN,
                status=ConnectorStatus.CONNECTED,
                created_at=now,
                updated_at=now,
            ),
            credential=ProviderCredentialDAO(access_token="session-lifecycle-secret"),
            binding=ConnectorBindingDAO(
                connector_id="session_write",
                connection_id=connection_id,
                transport_mode=ConnectorTransportMode.NATIVE,
                adapter_ref=_ADAPTER_REF,
                cached_actions=SessionWriteConnector().actions(),
                created_at=now,
                updated_at=now,
            ),
            expected_connection_id=None,
            expected_security_version=None,
            expected_credential_version=None,
        )
    finally:
        await repository.close()


def _write_call_turns(*, call_ids: tuple[str, ...]) -> list[AIMessage]:
    """Script one write tool call and one final answer per prompt."""
    responses: list[AIMessage] = []
    for call_id in call_ids:
        responses.append(
            FauxChatModel.assistant_message(
                tool_calls=[
                    FauxChatModel.tool_call_dict(
                        name="session_write_write_value", args={"value": call_id}, call_id=call_id
                    )
                ]
            )
        )
        responses.append(FauxChatModel.assistant_message(content=f"{call_id} done"))
    return responses


@contextmanager
def _scripted_model(*, model: FauxChatModel) -> Iterator[None]:
    """Route the lazy session build to the scripted third-party model boundary."""
    with (
        patch(
            "src.agents.slo_agent.graph.LLMFactory.create",
            return_value=LLMBuildResult(llm=model, supports_explicit_caching=False),
        ),
        CredentialResolver.bind_build_credential(
            credential=CredentialDAO(
                provider=ProviderName.OPENAI, auth_type=AuthType.API_KEY, access_token="session-openai-key"
            )
        ),
    ):
        yield


def _isolate_openai_auth(*, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point session admission at a disposable OpenAI API-key auth file."""
    auth_file: Path = tmp_path / "auth" / "authentication.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text(
        json.dumps(
            {
                "providers": {
                    "openai": {
                        "provider": "openai",
                        "auth_type": "api_key",
                        "access_token": "session-openai-key",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SLO_AUTH_FILE", str(auth_file))


def _audit_rows(*, connectors_dir: Path) -> list[tuple[str, str, str]]:
    """Read persisted action audit rows in insertion order."""
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        return database.execute(
            "SELECT action_id, decision, outcome FROM action_audit_log ORDER BY rowid"
        ).fetchall()


async def test_session_and_standalone_wiring_gate_attach_failed_switch_and_bridge_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late gate reaches already-bound tools; teardown cancels parked approval; close is idempotent."""
    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    _isolate_openai_auth(tmp_path=tmp_path, monkeypatch=monkeypatch)
    await _seed_session_binding(connectors_dir=connectors_dir)
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service.set_policy(
        connector_id="session_write", action_id="write_value", mode=ActionPolicyMode.CONFIRM
    )
    await service.close()
    model: FauxChatModel = FauxChatModel(
        responses=_write_call_turns(call_ids=("call-headless", "call-approved", "call-parked"))
    )
    session: SloAgentSession = SloAgentSession.build(
        config=SessionConfigDAO(workdir=tmp_path, model_name="gpt-5.4", enable_history=False)
    )
    try:
        with _scripted_model(model=model):
            headless_events = [event async for event in session.invoke(text="Write headless.")]
            built_agent: object = session.agent
            approving_gate: ApprovingGate = ApprovingGate()
            session.set_connector_confirmation_gate(gate=approving_gate)
            approved_events = [event async for event in session.invoke(text="Write approved.")]
            assert session.agent is built_agent
            rejected_selection: str = await session.prepare_model_selection(model_name="not-a-real-model")
            assert session.active_model_name == "gpt-5.4", rejected_selection

            parked_gate: ParkedGate = ParkedGate()
            session.set_connector_confirmation_gate(gate=parked_gate)

            async def consume_parked_run() -> None:
                """Drain the run that parks inside connector confirmation."""
                async for _event in session.invoke(text="Write parked."):
                    pass

            parked_run: asyncio.Task[None] = asyncio.create_task(consume_parked_run())
            async with asyncio.timeout(10.0):
                await parked_gate.request_parked.wait()
            async with asyncio.timeout(10.0):
                await session.close_agent_resources()
            async with asyncio.timeout(10.0):
                await asyncio.gather(parked_run, return_exceptions=True)

        headless_results = [event for event in headless_events if event.kind == "tool_result"]
        approved_results = [event for event in approved_events if event.kind == "tool_result"]
        assert str(headless_results[0].content) == (
            'Error: connector_action_failed: {"error_type":"ConnectorConfirmationDeniedError",'
            '"error_code":"confirmation_unavailable_headless","outcome_uncertain":false,'
            '"reconciliation_ids":{},"verification_hint":null}'
        )
        assert '"dispatched":{"value":"call-approved"}' in str(approved_results[0].content)
        assert [request.tool_call_id for request in approving_gate.requests] == ["call-approved"]
        assert parked_gate.cancel_reasons == ["session_resources_closed"]
        assert _audit_rows(connectors_dir=connectors_dir) == [
            ("write_value", "denied_headless", "blocked"),
            ("write_value", "confirmed", "succeeded"),
            ("write_value", "cancelled", "cancelled"),
        ]
        await session.close_agent_resources()
    finally:
        await session.close_agent_resources()


async def test_bridge_route_stays_local_only_and_mutating_connector_batches_run_sequentially(
    tmp_path: Path,
) -> None:
    """Keep claude-bridge local-only while READ-only connector batches may run concurrently."""
    connectors_dir: Path = tmp_path / "connectors"
    await _seed_session_binding(connectors_dir=connectors_dir)
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    try:
        bridge_tools: list[BaseTool] = default_tools_for_model(
            model_name="claude-bridge:sonnet", connector_service=service, gate_holder=ConfirmationGateHolder()
        )
        assert [tool.name for tool in bridge_tools] == [tool.name for tool in create_local_tools()]

        default_tools: list[BaseTool] = default_tools_for_model(
            model_name="gpt-5.4", connector_service=service, gate_holder=ConfirmationGateHolder()
        )
        read_only_names: frozenset[str] = frozenset(
            tool.name for tool in default_tools if ConnectorToolFactory.is_read_only_tool(tool=tool)
        )
        assert read_only_names == frozenset({"session_write_read_value"})
        read_batch = plan_tool_batch(
            calls=[
                {"id": "r1", "name": "session_write_read_value", "args": {"value": "a"}},
                {"id": "r2", "name": "read", "args": {"path": "x"}},
            ],
            read_only_tool_names=read_only_names,
        )
        write_batch = plan_tool_batch(
            calls=[
                {"id": "w1", "name": "session_write_write_value", "args": {"value": "a"}},
                {"id": "w2", "name": "session_write_write_value", "args": {"value": "b"}},
            ],
            read_only_tool_names=read_only_names,
        )
        assert read_batch.run_concurrently is True
        assert write_batch.run_concurrently is False
    finally:
        await service.close()


async def test_session_build_without_connector_database_creates_no_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plugin name inspection and lazy tool assembly never create connector persistence."""
    connectors_dir: Path = tmp_path / "absent-connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    _isolate_openai_auth(tmp_path=tmp_path, monkeypatch=monkeypatch)
    model: FauxChatModel = FauxChatModel(responses=[FauxChatModel.assistant_message(content="ready")])
    session: SloAgentSession = SloAgentSession.build(
        config=SessionConfigDAO(workdir=tmp_path, model_name="gpt-5.4", enable_history=False)
    )
    try:
        with _scripted_model(model=model):
            events = [event async for event in session.invoke(text="Hello.")]
        assert any(event.kind != "tool_result" for event in events)
        assert ConnectorToolFactory.read_active_tool_names_sync(connectors_dir=connectors_dir) == frozenset()
        assert not connectors_dir.exists()
    finally:
        await session.close_agent_resources()
    assert not connectors_dir.exists()
