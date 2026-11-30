"""Pilot journeys for connector confirmation screens and serialized gate ownership."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import ClassVar, Optional
from uuid import uuid4

import pytest
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    ConnectorActionClass,
    ConfirmationPreviewContentSectionDAO,
    ConfirmationPreviewFieldDAO,
)
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
)
from src.agents.providers import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_resolver import CredentialResolver
from src.tui.app import SloTUI
from src.tui.connectors.confirmation_screen import (
    ConnectorActionConfirmationScreen,
    TuiConfirmationGate,
)
from src.tui.theme import SLO_DARK_THEME, SLO_DEFAULT_THEME


class ConfirmationHarness(App[None]):
    """Present confirmation screens using the same callback/push lifecycle as SloTUI."""

    def __init__(self) -> None:
        """Initialize the screen registry used by gate callbacks."""
        super().__init__()
        self.register_theme(SLO_DARK_THEME)
        self.register_theme(SLO_DEFAULT_THEME)
        self.theme = SLO_DARK_THEME.name
        self.screens_by_confirmation_id: dict[str, ConnectorActionConfirmationScreen] = {}
        self.gate: TuiConfirmationGate = TuiConfirmationGate(presenter=self)

    def compose(self) -> ComposeResult:
        """Provide the real Textual screen stack with a minimal base screen."""
        yield Static(content="Conversation", markup=False)

    def present_connector_confirmation(
        self,
        *,
        request: ActionConfirmationRequestDAO,
        on_closed: Callable[[Optional[ApprovalResultDAO]], None],
    ) -> None:
        """Push the request's modal and return its result to the waiting gate."""
        screen: ConnectorActionConfirmationScreen = ConnectorActionConfirmationScreen(request=request)
        self.screens_by_confirmation_id[request.confirmation_id] = screen

        def finish(result: Optional[ApprovalResultDAO]) -> None:
            """Remove only the screen whose callback just settled."""
            if self.screens_by_confirmation_id.get(request.confirmation_id) is screen:
                del self.screens_by_confirmation_id[request.confirmation_id]
            on_closed(result)

        self.push_screen(screen=screen, callback=finish)

    def withdraw_connector_confirmation(self, *, confirmation_id: str, reason: str) -> None:
        """Ask the owned screen to withdraw without popping a covering screen."""
        del reason
        screen: Optional[ConnectorActionConfirmationScreen] = self.screens_by_confirmation_id.get(
            confirmation_id
        )
        if screen is not None:
            screen.withdraw()


class CoveringScreen(ModalScreen[None]):
    """Temporary modal used to prove covered confirmation withdrawal is deferred safely."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss_cover", "Close")]

    def compose(self) -> ComposeResult:
        """Render the cover above a pending action confirmation."""
        yield Static(content="Cover", markup=False)

    def action_dismiss_cover(self) -> None:
        """Close the cover and allow the withdrawn confirmation to resume."""
        self.dismiss(result=None)


def _confirmation_request(
    *, content: str = "literal [text] <all>\nsecond line"
) -> ActionConfirmationRequestDAO:
    """Build one complete immutable action request for screen journeys."""
    preview_section: ConfirmationPreviewContentSectionDAO = ConfirmationPreviewContentSectionDAO(
        title="Message body",
        content=content,
        char_count=len(content),
        byte_count=len(content.encode("utf-8")),
        content_sha256="0" * 64,
    )
    preview_text: str = f"Target: account\nMessage body: {content}"
    preview: ActionConfirmationPreviewDAO = ActionConfirmationPreviewDAO(
        headline="Send the message",
        target_fields=(ConfirmationPreviewFieldDAO(label="Recipient", value="person@example.test"),),
        content_sections=(preview_section,),
        total_chars=len(preview_text),
        total_bytes=len(preview_text.encode("utf-8")),
    )
    return ActionConfirmationRequestDAO(
        confirmation_id=str(uuid4()),
        tool_call_id="call-confirmation-1",
        connector_id="gmail",
        action_id="gmail_send_message",
        account_label="person@example.test",
        action_class=ConnectorActionClass.MUTATING,
        payload_sha256="1" * 64,
        authorization_fingerprint="2" * 64,
        preview=preview,
    )


async def _wait_for_confirmation_screen(
    *, app: ConfirmationHarness, confirmation_id: str
) -> ConnectorActionConfirmationScreen:
    """Wait for Textual to mount the requested confirmation before interacting."""
    async with asyncio.timeout(2.0):
        while confirmation_id not in app.screens_by_confirmation_id:
            await asyncio.sleep(0)
        screen: ConnectorActionConfirmationScreen = app.screens_by_confirmation_id[confirmation_id]
        while not screen.is_mounted:
            await asyncio.sleep(0)
    return screen


async def test_confirmation_modal_shows_full_literal_preview_and_denies_by_default() -> None:
    """Render all preview bytes literally, focus Deny, and approve only on explicit selection."""
    app: ConfirmationHarness = ConfirmationHarness()
    request: ActionConfirmationRequestDAO = _confirmation_request()

    async with app.run_test(size=(80, 24)) as pilot:
        approval_task: asyncio.Task[ApprovalResultDAO] = asyncio.create_task(
            app.gate.request_approval(request=request)
        )
        screen: ConnectorActionConfirmationScreen = await _wait_for_confirmation_screen(
            app=app, confirmation_id=request.confirmation_id
        )
        await pilot.pause()

        preview_widget: Static = screen.query_one("#confirmation-preview", Static)
        preview_text: str = str(preview_widget.render())
        assert screen.query_one("#confirmation-deny", Button).has_focus
        assert "person@example.test" in preview_text
        assert "literal [text] <all>" in preview_text
        assert "second line" in preview_text

        await pilot.click("#confirmation-approve")
        approval: ApprovalResultDAO = await approval_task
        assert approval.approved is True
        assert approval.confirmation_id == request.confirmation_id
        assert app.screen is app.screen_stack[0]

    await app.gate.close()


async def test_confirmation_gate_cancels_active_and_queued_waiters_without_late_screens() -> None:
    """Invalidate both the visible request and its queue before either can approve a mutation."""
    app: ConfirmationHarness = ConfirmationHarness()
    first_request: ActionConfirmationRequestDAO = _confirmation_request()
    second_request: ActionConfirmationRequestDAO = _confirmation_request(content="second action")

    async with app.run_test(size=(80, 24)):
        first_task: asyncio.Task[ApprovalResultDAO] = asyncio.create_task(
            app.gate.request_approval(request=first_request)
        )
        await _wait_for_confirmation_screen(app=app, confirmation_id=first_request.confirmation_id)
        second_task: asyncio.Task[ApprovalResultDAO] = asyncio.create_task(
            app.gate.request_approval(request=second_request)
        )
        await asyncio.sleep(0)

        await app.gate.cancel_all(reason="operator_abort")
        outcomes: Sequence[object] = await asyncio.gather(first_task, second_task, return_exceptions=True)
        assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
        await asyncio.sleep(0)
        assert len(app.screen_stack) == 1
        assert app.screens_by_confirmation_id == {}

        from src.connectors.errors import ConnectorConfirmationDeniedError

        with pytest.raises(ConnectorConfirmationDeniedError, match="confirmation_replayed"):
            await app.gate.request_approval(request=first_request)
        assert len(app.screen_stack) == 1

    await app.gate.close()


async def test_slo_tui_abort_cancels_active_and_queued_connector_approvals(tmp_path: Path) -> None:
    """Route /abort through SloTUI and withdraw its actual screen-stack confirmations."""
    session: SloAgentSession = SloAgentSession(
        agent=SloAgent(llm=FauxChatModel(responses=[]), cwd=str(tmp_path), tools=[]),
        workdir=tmp_path,
        session_id="connector-confirmation-abort",
        enable_history=False,
    )
    app: SloTUI = SloTUI(session=session)
    first_request: ActionConfirmationRequestDAO = _confirmation_request()
    second_request: ActionConfirmationRequestDAO = _confirmation_request(content="queued preview")
    credential: CredentialDAO = CredentialDAO(
        provider=ProviderName.OPENAI,
        auth_type=AuthType.API_KEY,
        access_token="connector-screen-test-openai-key",
    )

    with CredentialResolver.bind_build_credential(credential=credential):
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            first_task: asyncio.Task[ApprovalResultDAO] = asyncio.create_task(
                app._connector_confirmation_gate.request_approval(request=first_request)
            )
            await _wait_for_app_confirmation(app=app, confirmation_id=first_request.confirmation_id)
            second_task: asyncio.Task[ApprovalResultDAO] = asyncio.create_task(
                app._connector_confirmation_gate.request_approval(request=second_request)
            )
            await asyncio.sleep(0)

            await app._dispatch_slash_command(line="/abort")
            async with asyncio.timeout(5.0):
                outcomes: Sequence[object] = await asyncio.gather(
                    first_task, second_task, return_exceptions=True
                )
            await pilot.pause()

            assert all(isinstance(outcome, asyncio.CancelledError) for outcome in outcomes)
            assert len(app.screen_stack) == 1
            assert app._connector_confirmation_screens == {}


async def _wait_for_app_confirmation(*, app: SloTUI, confirmation_id: str) -> None:
    """Wait until SloTUI has mounted the requested real confirmation screen."""
    async with asyncio.timeout(2.0):
        while confirmation_id not in app._connector_confirmation_screens:
            await asyncio.sleep(0)
        screen: ConnectorActionConfirmationScreen = app._connector_confirmation_screens[confirmation_id]
        while not screen.is_mounted:
            await asyncio.sleep(0)


async def test_confirmation_gate_withdraws_covered_screen_only_after_cover_closes() -> None:
    """Cancel a covered request without accidentally popping the unrelated modal."""
    app: ConfirmationHarness = ConfirmationHarness()
    request: ActionConfirmationRequestDAO = _confirmation_request()

    async with app.run_test(size=(80, 24)) as pilot:
        approval_task: asyncio.Task[ApprovalResultDAO] = asyncio.create_task(
            app.gate.request_approval(request=request)
        )
        screen: ConnectorActionConfirmationScreen = await _wait_for_confirmation_screen(
            app=app, confirmation_id=request.confirmation_id
        )
        await pilot.pause()
        app.push_screen(screen=CoveringScreen())
        await pilot.pause()

        await app.gate.cancel_all(reason="session_replaced")
        assert app.screen is not screen
        assert isinstance(app.screen, CoveringScreen)
        with pytest.raises(asyncio.CancelledError):
            await approval_task

        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is app.screen_stack[0]
        assert not screen.is_attached
        assert app.screens_by_confirmation_id == {}

    await app.gate.close()


async def _wait_for_audit_rows(
    *, pilot: object, connectors_dir: Path, action_id: str, row_count: int
) -> list[tuple[str, str]]:
    """Poll persisted action audit rows until the run has recorded its terminal outcomes."""
    import sqlite3

    async with asyncio.timeout(10.0):
        while True:
            with sqlite3.connect(connectors_dir / "connectors.db") as database:
                audit_rows: list[tuple[str, str]] = database.execute(
                    "SELECT decision, outcome FROM action_audit_log WHERE action_id = ? ORDER BY rowid",
                    (action_id,),
                ).fetchall()
            if len(audit_rows) >= row_count:
                return audit_rows
            await pilot.pause()  # type: ignore[attr-defined]


async def _wait_for_modal_withdrawal_before_hard_cancel(*, app: SloTUI, pilot: object) -> None:
    """Require ^C to withdraw connector modals before the 2.0s hard-cancel grace could do it."""
    async with asyncio.timeout(1.5):
        while any(isinstance(screen, ConnectorActionConfirmationScreen) for screen in app.screen_stack):
            await pilot.pause()  # type: ignore[attr-defined]


class BuildingSessionFactory:
    """Build real lazy sessions at SloTUI's replacement seam and retain them for assertions."""

    def __init__(self) -> None:
        """Start without built sessions."""
        self.sessions: list[SloAgentSession] = []

    def __call__(self, *, config: object, allow_pending_preparation: bool) -> SloAgentSession:
        """Build one real session from the replacement config."""
        from src.agents.slo_agent.sessions.dao import SessionConfigDAO

        assert isinstance(config, SessionConfigDAO)
        session: SloAgentSession = SloAgentSession.build(
            config=config, allow_pending_preparation=allow_pending_preparation
        )
        self.sessions.append(session)
        return session


async def test_new_session_reattaches_gate_and_ctrl_c_withdraws_live_connector_modal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After /new, a successor's CONFIRM write opens the TUI modal; ^C withdraws it and audits cancellation."""
    import sqlite3

    from src.agents.slo_agent.sessions.dao import SessionConfigDAO
    from src.connectors.dao import ActionPolicyMode
    from src.connectors.service import ConnectorService
    from src.tui.components.prompt_input.component import PromptInputComponent
    from tests.connectors.test_session_lifecycle import (
        _isolate_openai_auth,
        _scripted_model,
        _seed_session_binding,
        _write_call_turns,
    )

    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    _isolate_openai_auth(tmp_path=tmp_path, monkeypatch=monkeypatch)
    await _seed_session_binding(connectors_dir=connectors_dir)
    policy_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await policy_service.set_policy(
        connector_id="session_write", action_id="write_value", mode=ActionPolicyMode.CONFIRM
    )
    await policy_service.close()
    factory: BuildingSessionFactory = BuildingSessionFactory()
    initial_session: SloAgentSession = factory(
        config=SessionConfigDAO(workdir=tmp_path, history_root=tmp_path / "history", model_name="gpt-5.4"),
        allow_pending_preparation=True,
    )
    app: SloTUI = SloTUI(session=initial_session, session_factory=factory)
    model: FauxChatModel = FauxChatModel(responses=_write_call_turns(call_ids=("call-after-new",)))

    with _scripted_model(model=model):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.query_one(PromptInputComponent).load_text("/new")
            await pilot.press("enter")
            async with asyncio.timeout(10.0):
                while len(factory.sessions) < 2:
                    await pilot.pause()
            await pilot.pause()

            app.query_one(PromptInputComponent).load_text("Write the value.")
            await pilot.press("enter")
            async with asyncio.timeout(10.0):
                while not isinstance(app.screen, ConnectorActionConfirmationScreen):
                    await pilot.pause()
            confirmation_screen: ConnectorActionConfirmationScreen = app.screen
            assert confirmation_screen.query_one("#confirmation-deny", Button).has_focus
            preview_text: str = str(confirmation_screen.query_one("#confirmation-preview", Static).render())
            assert "Write call-after-new" in preview_text
            assert "call-after-new" in preview_text

            await pilot.press("ctrl+c")
            await _wait_for_modal_withdrawal_before_hard_cancel(app=app, pilot=pilot)
            await _wait_for_audit_rows(
                pilot=pilot, connectors_dir=connectors_dir, action_id="write_value", row_count=1
            )
            for _ in range(20):
                await pilot.pause()
            assert not confirmation_screen.is_attached
            assert not isinstance(app.screen, ConnectorActionConfirmationScreen)

    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        audit_rows: list[tuple[str, str]] = database.execute(
            "SELECT decision, outcome FROM action_audit_log WHERE action_id = 'write_value'"
        ).fetchall()
    assert audit_rows == [("cancelled", "cancelled")]


async def test_concurrent_read_confirm_calls_serialize_and_ctrl_c_invalidates_active_and_queued_modal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two concurrent READ+CONFIRM calls show one modal at a time; ^C cancels both with no late modal."""
    import sqlite3

    from src.agents.slo_agent.sessions.dao import SessionConfigDAO
    from src.connectors.dao import ActionPolicyMode
    from src.connectors.service import ConnectorService
    from src.tui.components.prompt_input.component import PromptInputComponent
    from tests.connectors.test_session_lifecycle import (
        _isolate_openai_auth,
        _scripted_model,
        _seed_session_binding,
    )

    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    _isolate_openai_auth(tmp_path=tmp_path, monkeypatch=monkeypatch)
    await _seed_session_binding(connectors_dir=connectors_dir)
    policy_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await policy_service.set_policy(
        connector_id="session_write", action_id="read_value", mode=ActionPolicyMode.CONFIRM
    )
    await policy_service.close()
    session: SloAgentSession = SloAgentSession.build(
        config=SessionConfigDAO(workdir=tmp_path, history_root=tmp_path / "history", model_name="gpt-5.4"),
        allow_pending_preparation=True,
    )
    app: SloTUI = SloTUI(session=session)
    model: FauxChatModel = FauxChatModel(
        responses=[
            FauxChatModel.assistant_message(
                tool_calls=[
                    FauxChatModel.tool_call_dict(
                        name="session_write_read_value", args={"value": "first"}, call_id="call-first"
                    ),
                    FauxChatModel.tool_call_dict(
                        name="session_write_read_value", args={"value": "second"}, call_id="call-second"
                    ),
                ]
            ),
            FauxChatModel.assistant_message(content="reads done"),
        ]
    )
    mounted_confirmations: list[ConnectorActionConfirmationScreen] = []

    with _scripted_model(model=model):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.query_one(PromptInputComponent).load_text("Read both values.")
            await pilot.press("enter")
            async with asyncio.timeout(10.0):
                while not isinstance(app.screen, ConnectorActionConfirmationScreen):
                    await pilot.pause()
            for _ in range(20):
                await pilot.pause()
            mounted_confirmations.extend(
                screen for screen in app.screen_stack if isinstance(screen, ConnectorActionConfirmationScreen)
            )
            assert len(mounted_confirmations) == 1

            await pilot.press("ctrl+c")
            await _wait_for_modal_withdrawal_before_hard_cancel(app=app, pilot=pilot)
            await _wait_for_audit_rows(
                pilot=pilot, connectors_dir=connectors_dir, action_id="read_value", row_count=2
            )
            for _ in range(20):
                await pilot.pause()
            assert not any(
                isinstance(screen, ConnectorActionConfirmationScreen) for screen in app.screen_stack
            )

    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        audit_rows: list[tuple[str, str]] = database.execute(
            "SELECT decision, outcome FROM action_audit_log WHERE action_id = 'read_value'"
        ).fetchall()
    assert audit_rows == [("cancelled", "cancelled"), ("cancelled", "cancelled")]


async def test_app_shutdown_with_open_connector_modal_cancels_waiter_and_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exiting SloTUI while a connector modal is open settles the waiting tool as cancelled."""
    import sqlite3

    from src.agents.slo_agent.sessions.dao import SessionConfigDAO
    from src.connectors.dao import ActionPolicyMode
    from src.connectors.service import ConnectorService
    from src.tui.components.prompt_input.component import PromptInputComponent
    from tests.connectors.test_session_lifecycle import (
        _isolate_openai_auth,
        _scripted_model,
        _seed_session_binding,
        _write_call_turns,
    )

    connectors_dir: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    _isolate_openai_auth(tmp_path=tmp_path, monkeypatch=monkeypatch)
    await _seed_session_binding(connectors_dir=connectors_dir)
    policy_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await policy_service.set_policy(
        connector_id="session_write", action_id="write_value", mode=ActionPolicyMode.CONFIRM
    )
    await policy_service.close()
    session: SloAgentSession = SloAgentSession.build(
        config=SessionConfigDAO(workdir=tmp_path, history_root=tmp_path / "history", model_name="gpt-5.4"),
        allow_pending_preparation=True,
    )
    app: SloTUI = SloTUI(session=session)
    model: FauxChatModel = FauxChatModel(responses=_write_call_turns(call_ids=("call-at-shutdown",)))

    with _scripted_model(model=model):
        async with asyncio.timeout(30.0):
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                app.query_one(PromptInputComponent).load_text("Write at shutdown.")
                await pilot.press("enter")
                async with asyncio.timeout(10.0):
                    while not isinstance(app.screen, ConnectorActionConfirmationScreen):
                        await pilot.pause()
                app.exit()

    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        audit_rows: list[tuple[str, str]] = database.execute(
            "SELECT decision, outcome FROM action_audit_log WHERE action_id = 'write_value'"
        ).fetchall()
    assert audit_rows == [("cancelled", "cancelled")]
