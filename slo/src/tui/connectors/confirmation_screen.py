"""Serialized, fail-closed Textual confirmation for one frozen connector action."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import ClassVar, Optional, Protocol

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConfirmationReason,
)
from src.connectors.errors import ConnectorConfirmationDeniedError
from src.tui.widgets.literal_text_static import LiteralTextStatic

__all__ = ["ConnectorActionConfirmationScreen", "TuiConfirmationGate"]


class ConnectorConfirmationPresenter(Protocol):
    """Narrow Textual screen-stack capability borrowed by the confirmation gate."""

    def present_connector_confirmation(
        self,
        *,
        request: ActionConfirmationRequestDAO,
        on_closed: Callable[[Optional[ApprovalResultDAO]], None],
    ) -> None:
        """Push one confirmation and return its single result to the waiting gate."""
        ...

    def withdraw_connector_confirmation(self, *, confirmation_id: str, reason: str) -> None:
        """Withdraw a specific active or covered confirmation without popping another screen."""
        ...


class ConnectorActionConfirmationScreen(ModalScreen[ApprovalResultDAO]):
    """Show the complete literal action preview and require an explicit approve button."""

    CSS_PATH = "confirmation_screen.tcss"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(key="escape", action="deny", description="Deny action", priority=True)
    ]

    def __init__(self, *, request: ActionConfirmationRequestDAO) -> None:
        """Capture the exact immutable authorization request before displaying it."""
        super().__init__()
        self._request: ActionConfirmationRequestDAO = request
        self._decided: bool = False
        self._pending_result: Optional[ApprovalResultDAO] = None
        self._preview_text: str = self._render_complete_preview(request=request)

    def compose(self) -> ComposeResult:
        """Keep the deny/approve choices fixed while the complete preview scrolls."""
        with Vertical(id="connector-confirmation-dialog"):
            yield Static(content="Confirm connector action", markup=False, classes="confirmation-title")
            with VerticalScroll(id="connector-confirmation-summary"):
                yield LiteralTextStatic(
                    content=self._preview_text,
                    id="confirmation-preview",
                    classes="confirmation-preview",
                )
            with Horizontal(id="connector-confirmation-actions"):
                yield Button(label="Deny", id="confirmation-deny", variant="default")
                yield Button(label="Approve action", id="confirmation-approve", variant="primary")

    def on_mount(self) -> None:
        """Focus Deny so the default keyboard path refuses the external action."""
        self.query_one("#confirmation-deny", Button).focus()

    @on(Button.Pressed)
    def _choose_action(self, event: Button.Pressed) -> None:
        """Return an exact approval only when the explicit approve button was pressed."""
        event.stop()
        self._decide(approved=event.button.id == "confirmation-approve")

    def action_deny(self) -> None:
        """Deny the pending action on Escape."""
        self._decide(approved=False)

    def withdraw(self) -> None:
        """Mark the request cancelled and close only when this screen is the active modal."""
        self._decide(approved=False, decision_reason="cancelled")

    def on_screen_resume(self) -> None:
        """Finish a prior withdrawal only after any covering screen has left."""
        self._close_if_active()

    def _decide(
        self,
        *,
        approved: bool,
        decision_reason: Optional[ConfirmationReason] = None,
    ) -> None:
        """Record the first operator choice and wait safely if another screen covers it."""
        if self._decided:
            return
        self._decided = True
        resolved_reason: ConfirmationReason = decision_reason or (
            "user_approved" if approved else "user_denied"
        )
        self._pending_result = ApprovalResultDAO(
            confirmation_id=self._request.confirmation_id,
            tool_call_id=self._request.tool_call_id,
            payload_sha256=self._request.payload_sha256,
            authorization_fingerprint=self._request.authorization_fingerprint,
            approved=approved,
            decision_reason=resolved_reason,
        )
        self._close_if_active()

    def _close_if_active(self) -> None:
        """Dismiss this screen once without popping a newer screen above it."""
        if self._pending_result is None or not self.is_active:
            return
        approval_result: ApprovalResultDAO = self._pending_result
        self._pending_result = None
        self.dismiss(result=approval_result)

    @staticmethod
    def _render_complete_preview(*, request: ActionConfirmationRequestDAO) -> str:
        """Render every target and content section as literal text without truncation."""
        preview_lines: list[str] = [
            request.preview.headline,
            f"Connector: {request.connector_id}",
            f"Action: {request.action_id}",
            f"Account: {request.account_label}",
            f"Action class: {request.action_class.value}",
            f"Tool call: {request.tool_call_id}",
            "",
            "Targets:",
        ]
        preview_lines.extend(
            f"{target_field.label}: {target_field.value}" for target_field in request.preview.target_fields
        )
        for section in request.preview.content_sections:
            preview_lines.extend(("", section.title, section.content))
        return "\n".join(preview_lines)


class TuiConfirmationGate:
    """Serialize per-session confirmations and join active and queued work on cancellation."""

    def __init__(self, *, presenter: ConnectorConfirmationPresenter) -> None:
        """Bind a borrowed Textual presenter without mounting screens or starting work."""
        self._presenter: ConnectorConfirmationPresenter = presenter
        self._queue_lock: asyncio.Lock = asyncio.Lock()
        self._generation: int = 0
        self._used_confirmation_ids: set[str] = set()
        self._waiting_tasks: set[asyncio.Task[ApprovalResultDAO]] = set()
        self._active_confirmation_id: Optional[str] = None
        self._closed: bool = False

    @property
    def is_interactive(self) -> bool:
        """Report that the mounted Textual gate can collect an operator decision."""
        return not self._closed

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Display one confirmation at a time and reject stale queued requests after cancellation."""
        if self._closed:
            raise asyncio.CancelledError
        if request.confirmation_id in self._used_confirmation_ids:
            raise ConnectorConfirmationDeniedError("confirmation_replayed")
        confirmation_task: Optional[asyncio.Task[ApprovalResultDAO]] = asyncio.current_task()
        if confirmation_task is None:
            raise RuntimeError("Connector confirmation requires an asyncio task")
        self._used_confirmation_ids.add(request.confirmation_id)
        self._waiting_tasks.add(confirmation_task)
        request_generation: int = self._generation
        lock_acquired: bool = False
        try:
            await self._queue_lock.acquire()
            lock_acquired = True
            if self._closed or request_generation != self._generation:
                raise asyncio.CancelledError
            self._active_confirmation_id = request.confirmation_id
            approval_future: asyncio.Future[Optional[ApprovalResultDAO]] = (
                asyncio.get_running_loop().create_future()
            )
            self._presenter.present_connector_confirmation(
                request=request,
                on_closed=lambda approval_result: self._settle_approval_future(
                    approval_future=approval_future,
                    approval_result=approval_result,
                    request=request,
                ),
            )
            approval_result: Optional[ApprovalResultDAO] = await approval_future
            if approval_result is None:
                return self._build_cancelled_approval(request=request)
            return approval_result
        except asyncio.CancelledError:
            self._presenter.withdraw_connector_confirmation(
                confirmation_id=request.confirmation_id,
                reason="confirmation_cancelled",
            )
            raise
        finally:
            if self._active_confirmation_id == request.confirmation_id:
                self._active_confirmation_id = None
            if lock_acquired:
                self._queue_lock.release()
            self._waiting_tasks.discard(confirmation_task)

    async def cancel_all(self, *, reason: str) -> None:
        """Invalidate active and queued requests and join them before returning."""
        self._generation += 1
        waiting_tasks: tuple[asyncio.Task[ApprovalResultDAO], ...] = tuple(self._waiting_tasks)
        active_confirmation_id: Optional[str] = self._active_confirmation_id
        if active_confirmation_id is not None:
            self._presenter.withdraw_connector_confirmation(
                confirmation_id=active_confirmation_id,
                reason=reason,
            )
        current_task: Optional[asyncio.Task[object]] = asyncio.current_task()
        cancelled_tasks: list[asyncio.Task[ApprovalResultDAO]] = []
        for waiting_task in waiting_tasks:
            if waiting_task is current_task:
                continue
            if not waiting_task.done():
                waiting_task.cancel()
                cancelled_tasks.append(waiting_task)
        if cancelled_tasks:
            await asyncio.gather(*cancelled_tasks, return_exceptions=True)

    async def close(self) -> None:
        """Seal confirmation admission, withdraw every waiter and keep the borrowed presenter open."""
        if self._closed:
            return
        self._closed = True
        await self.cancel_all(reason="confirmation_gate_closed")

    @staticmethod
    def _settle_approval_future(
        *,
        approval_future: asyncio.Future[Optional[ApprovalResultDAO]],
        approval_result: Optional[ApprovalResultDAO],
        request: ActionConfirmationRequestDAO,
    ) -> None:
        """Settle a live result future once, translating an unlabelled close into cancellation."""
        if approval_future.done():
            return
        if approval_result is None:
            approval_future.set_result(TuiConfirmationGate._build_cancelled_approval(request=request))
            return
        approval_future.set_result(approval_result)

    @staticmethod
    def _build_cancelled_approval(*, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Return a non-approved result when Textual removes a screen without a choice."""
        return ApprovalResultDAO(
            confirmation_id=request.confirmation_id,
            tool_call_id=request.tool_call_id,
            payload_sha256=request.payload_sha256,
            authorization_fingerprint=request.authorization_fingerprint,
            approved=False,
            decision_reason="cancelled",
        )
