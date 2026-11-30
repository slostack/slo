"""Shared Google connector journey harness: real SloTUI, service, executor and SQLite, no patching.

Only the third-party Google HTTP boundary is replaced (local aiohttp servers addressed through each
adapter's public base-URL seam) and the LLM is the scripted ``FauxChatModel`` injected into a real
``SloAgent``. The real ``TuiConfirmationGate`` is bound to the real ``SloTUI`` presenter.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional
from uuid import uuid4

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
import pytest
from pydantic import BaseModel, ConfigDict, Field
from textual.containers import VerticalScroll
from textual.pilot import Pilot
from textual.widgets import Button

from src.agents.providers import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.slo_agent.tool_execution.dao import (
    ToolCallEnvelopeDAO,
    ToolConcurrencyClass,
    ToolExecutionPlanDAO,
)
from src.agents.slo_agent.tool_execution.executors import SequentialToolExecutor
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_resolver import CredentialResolver
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.dao import (
    ConnectorActionSpecDAO,
    ConnectorBindingDAO,
    ConnectorTransportMode,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConfirmationGateHolder,
)
from src.connectors.protocol import ConnectorAdapter
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.tui.app import SloTUI
from src.tui.components.prompt_input.component import PromptInputComponent
from src.tui.connectors.confirmation_screen import ConnectorActionConfirmationScreen, TuiConfirmationGate
from tests.connectors.test_google_auth import build_google_context
from tests.connectors.test_session_lifecycle import _isolate_openai_auth

ConfirmationDecision = Literal["approve", "deny", "escape"]
_BOUNDED_WAIT_SECONDS: float = 10.0


class AuditRowDAO(BaseModel):
    """One persisted action audit row read back from the real connectors.db."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action_id: str = Field(description="Audited connector action identifier.")
    decision: str = Field(description="Persisted permission decision.")
    outcome: str = Field(description="Persisted action outcome.")
    summary_redacted: str = Field(description="Persisted bounded redacted summary.")


class LocalGoogleRegistry(ConnectorRegistry):
    """Resolve locally addressed Google adapters while keeping production descriptors and other entries."""

    def __init__(self, *, adapters: Mapping[str, ConnectorAdapter]) -> None:
        """Borrow protocol-complete adapters whose HTTP origins point at local servers."""
        self._adapters: dict[str, ConnectorAdapter] = dict(adapters)

    def resolve(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str] = None,
        config: Optional[Mapping[str, object]] = None,
    ) -> ConnectorAdapter:
        """Return the injected adapter for a Google connector, else production resolution."""
        adapter: Optional[ConnectorAdapter] = self._adapters.get(connector_id)
        if adapter is not None:
            return adapter
        return super().resolve(connector_id=connector_id, adapter_ref=adapter_ref, config=config)


def build_google_service(
    *, connectors_dir: Path, adapters: Mapping[str, ConnectorAdapter]
) -> tuple[ConnectorService, ConnectorMetadataRepository]:
    """Compose the real connector service, locks, refresher and SQLite around injected adapters."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    service: ConnectorService = ConnectorService(
        repository=repository,
        registry=LocalGoogleRegistry(adapters=adapters),
        lock_manager=lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
    )
    return service, repository


async def seed_google_connection(
    *,
    repository: ConnectorMetadataRepository,
    granted_scopes: tuple[str, ...],
    cached_actions_by_connector: Mapping[str, tuple[ConnectorActionSpecDAO, ...]],
    expires_at: Optional[datetime] = None,
) -> tuple[ProviderConnectionDAO, ProviderCredentialDAO]:
    """Commit one shared Google account and one binding per connector into the real database."""
    context = build_google_context()
    connection: ProviderConnectionDAO = context.connection.model_copy(
        update={"granted_scopes": granted_scopes, "expires_at": expires_at}
    )
    now: datetime = datetime.now(timezone.utc)
    bindings: list[ConnectorBindingDAO] = [
        ConnectorBindingDAO(
            connector_id=connector_id,
            connection_id=connection.connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            cached_actions=cached_actions,
            created_at=now,
            updated_at=now,
        )
        for connector_id, cached_actions in cached_actions_by_connector.items()
    ]
    await repository.open()
    await repository.commit_connection_atomic(
        connection=connection,
        credential=context.credential,
        binding=bindings[0],
        expected_connection_id=None,
        expected_security_version=None,
        expected_credential_version=None,
    )
    for sibling_binding in bindings[1:]:
        await repository.upsert_binding_only(
            binding=sibling_binding,
            expected_connection_security_version=connection.security_version,
        )
    return connection, context.credential


def read_audit_rows(*, repository: ConnectorMetadataRepository) -> list[AuditRowDAO]:
    """Read every persisted audit row in insertion order."""
    with sqlite3.connect(repository.db_path) as database:
        rows: list[tuple[str, str, str, str]] = database.execute(
            "SELECT action_id, decision, outcome, summary_redacted FROM action_audit_log ORDER BY rowid"
        ).fetchall()
    return [
        AuditRowDAO(action_id=row[0], decision=row[1], outcome=row[2], summary_redacted=row[3])
        for row in rows
    ]


async def invoke_tool(*, tool: BaseTool, tool_call_id: str, arguments: dict[str, object]) -> ToolMessage:
    """Execute one bound connector tool through the production sequential executor."""
    executor: SequentialToolExecutor = SequentialToolExecutor(tools_by_name={tool.name: tool})
    tool_messages: list[ToolMessage] = await executor.execute(
        plan=ToolExecutionPlanDAO(
            run_concurrently=False,
            calls=[
                ToolCallEnvelopeDAO(
                    source_index=0,
                    call={"id": tool_call_id, "name": tool.name, "args": arguments},
                    concurrency_class=ToolConcurrencyClass.MUTATING,
                )
            ],
        )
    )
    return tool_messages[0]


class ApprovingConfirmationGate:
    """Interactive gate that approves the exact request and optionally changes state first."""

    is_interactive: bool = True

    def __init__(self, *, before_approval: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        """Start with no requests; ``before_approval`` is an awaitable factory run during Stage B."""
        self.requests: list[ActionConfirmationRequestDAO] = []
        self._before_approval: Optional[Callable[[], Awaitable[None]]] = before_approval

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Optionally mutate committed state while the operator is deciding, then approve exactly."""
        self.requests.append(request)
        if self._before_approval is not None:
            await self._before_approval()
        return ApprovalResultDAO(
            confirmation_id=request.confirmation_id,
            tool_call_id=request.tool_call_id,
            payload_sha256=request.payload_sha256,
            authorization_fingerprint=request.authorization_fingerprint,
            approved=True,
            decision_reason="user_approved",
        )

    async def cancel_all(self, *, reason: str) -> None:
        """Own no queued work."""
        return None

    async def close(self) -> None:
        """Own no resources."""
        return None


class GoogleTuiJourney:
    """Drive one real SloTUI session through prompts and connector confirmation modals."""

    def __init__(self, *, app: SloTUI, pilot: Pilot[None], session: SloAgentSession) -> None:
        """Borrow the running app, its pilot and the real session it drives."""
        self.app: SloTUI = app
        self._pilot: Pilot[None] = pilot
        self._session: SloAgentSession = session

    async def submit_prompt(self, *, text: str) -> None:
        """Type one prompt into the real prompt input and press Enter."""
        self.app.query_one(PromptInputComponent).load_text(text)
        await self._pilot.press("enter")

    async def await_confirmation(self) -> ConnectorActionConfirmationScreen:
        """Wait, bounded, until the production service mounts a confirmation modal."""
        try:
            async with asyncio.timeout(_BOUNDED_WAIT_SECONDS):
                while not isinstance(self.app.screen, ConnectorActionConfirmationScreen):
                    await self._pilot.pause()
        except TimeoutError as error:
            raise AssertionError(
                f"no confirmation mounted: screen={type(self.app.screen).__name__}, "
                f"running={self._session.is_running}"
            ) from error
        screen = self.app.screen
        assert isinstance(screen, ConnectorActionConfirmationScreen)
        return screen

    async def painted_preview(self, *, screen: ConnectorActionConfirmationScreen) -> str:
        """Scroll the preview region and rebuild every painted row in content order.

        Each compositor row inside the scroll region is keyed by its content line
        (scroll offset + row), so overlapping pages and wrapped lines are reconstructed once.
        """
        summary: VerticalScroll = screen.query_one("#connector-confirmation-summary", VerticalScroll)
        painted_lines: dict[int, str] = {}
        offset: int = 0
        for _page in range(500):
            summary.scroll_to(y=offset, animate=False, immediate=True)
            await self._pilot.pause()
            region = summary.scrollable_content_region
            strips = self.app.screen._compositor.render_strips()
            top: int = int(summary.scroll_offset.y)
            for row in range(region.height):
                strip = strips[region.y + row]
                painted_lines[top + row] = strip.crop(region.x, region.x + region.width).text
            if offset >= summary.max_scroll_y:
                return "\n".join(painted_lines[line] for line in sorted(painted_lines))
            offset += max(1, region.height - 1)
        raise AssertionError("confirmation preview never reached its last painted line")

    async def settle(
        self, *, screen: ConnectorActionConfirmationScreen, decision: ConfirmationDecision
    ) -> None:
        """Apply the operator decision via its real input path; Deny keeps default focus."""
        assert screen.query_one("#confirmation-deny", Button).has_focus
        if decision == "escape":
            await self._pilot.press("escape")
        else:
            await self._pilot.click(f"#confirmation-{decision}")
        await self.wait_until_idle()

    async def wait_until_idle(self) -> None:
        """Wait, bounded, until the current session turn finishes."""
        async with asyncio.timeout(_BOUNDED_WAIT_SECONDS):
            while self._session.is_running or isinstance(self.app.screen, ConnectorActionConfirmationScreen):
                await self._pilot.pause()
        await self._pilot.pause()


@asynccontextmanager
async def run_google_tui(
    *,
    workdir: Path,
    service: ConnectorService,
    model: FauxChatModel,
    size: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[GoogleTuiJourney]:
    """Mount SloTUI over a real session whose connector tools share the app's real TUI gate."""
    _isolate_openai_auth(tmp_path=workdir, monkeypatch=monkeypatch)
    gate_holder: ConfirmationGateHolder = ConfirmationGateHolder()
    agent: SloAgent = SloAgent(
        llm=model, cwd=str(workdir), connector_service=service, gate_holder=gate_holder
    )
    session: SloAgentSession = SloAgentSession(
        agent=agent, workdir=workdir, session_id=str(uuid4()), enable_history=False
    )
    app: SloTUI = SloTUI(session=session)
    gate_holder.set_gate(gate=TuiConfirmationGate(presenter=app))
    credential: CredentialDAO = CredentialDAO(
        provider=ProviderName.OPENAI, auth_type=AuthType.API_KEY, access_token="google-pilot-openai-key"
    )
    try:
        with CredentialResolver.bind_build_credential(credential=credential):
            async with app.run_test(size=size) as pilot:
                await pilot.pause()
                try:
                    yield GoogleTuiJourney(app=app, pilot=pilot, session=session)
                finally:
                    # The app closes only its own gate on exit; close this borrowed one first so a
                    # parked approval cannot deadlock channel-delivery shutdown (KB 112.a.2 gotcha).
                    await gate_holder.close()
    finally:
        await session.close_agent_resources()


_PAINT_NOISE: re.Pattern[str] = re.compile(r"[\s│╭╮╰╯─▔▁]")


def missing_painted_text(*, painted: str, expected: tuple[str, ...]) -> list[str]:
    """Return expected text absent from the painted preview, ignoring wrapping, borders and spacing."""
    flattened: str = _PAINT_NOISE.sub("", painted)
    return [text for text in expected if _PAINT_NOISE.sub("", text) not in flattened]


def scripted_tool_turns(*, calls: list[tuple[str, dict[str, object], str]]) -> FauxChatModel:
    """Script one tool call per prompt, each followed by a short assistant reply."""
    responses = []
    for tool_name, arguments, call_id in calls:
        responses.append(
            FauxChatModel.assistant_message(
                tool_calls=[FauxChatModel.tool_call_dict(name=tool_name, args=arguments, call_id=call_id)]
            )
        )
        responses.append(FauxChatModel.assistant_message(content=f"{call_id} settled."))
    return FauxChatModel(responses=responses)
