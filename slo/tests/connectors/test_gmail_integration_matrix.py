"""Gmail acceptance matrices through the real tool, executor, service, TUI and SQLite path.

Acceptance map (112.a.3 §8): A3 schema/default/invalid matrix for all six tools; A4 Layer 1 before
local ALLOW; A5/A6 real SloTUI painted preview with Escape/Deny/Approve, headless and oversized rules
and wire-MIME equality; A7 durable uncertainty for every write; A8 token-only refresh versus
security-changing Stage B races and invalid_grant redaction; A2/DEFER-112-A2-002 actual reduced
sibling re-consent denied at Layer 1. Only Google HTTP and the LLM are replaced.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import email.policy
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional, cast

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel, ConfigDict, Field

from src.auth.browser_host import BrowserHost
from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from src.connectors.adapters.gmail.dao import GMAIL_SCOPE_COMPOSE, GMAIL_SCOPE_READONLY, GMAIL_SCOPE_SEND
from src.connectors.adapters.google_auth import (
    GOOGLE_SCOPE_OPENID,
    GOOGLE_SCOPE_USERINFO_EMAIL,
    GoogleAuthClientConfigDAO,
    GoogleAuthHelper,
)
from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
from src.connectors.adapters.google_drive_docs.dao import SCOPE_DOCS_FULL, SCOPE_DRIVE_FULL
from src.connectors.dao import (
    ActionPolicyMode,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ConnectRequestDAO,
    RefreshResultDAO,
)
from src.connectors.errors import ConnectorError, ConnectorReauthRequiredError
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.registry import ConnectorRegistry
from src.connectors.service import ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from tests.connectors._fakes import StubIdentityProvider
from tests.connectors.adapters.google_drive_docs._google_pilot import (
    ApprovingConfirmationGate,
    AuditRowDAO,
    ConfirmationDecision,
    build_google_service,
    invoke_tool,
    missing_painted_text,
    read_audit_rows,
    run_google_tui,
    scripted_tool_turns,
    seed_google_connection,
)
from tests.connectors.test_gmail_acceptance import RecordingGmailAdapter
from tests.connectors.test_gmail_journey import LocalGoogleProviderRegistry
from tests.connectors.test_gmail_lifecycle import RecordingGoogleCallbacks

ALL_GMAIL_SCOPES: tuple[str, ...] = (GMAIL_SCOPE_READONLY, GMAIL_SCOPE_COMPOSE, GMAIL_SCOPE_SEND)
_ACCOUNT: str = "user@example.com"
_OVERSIZED_BODY: str = "x" * 70_000
_THREAD_METADATA: dict[str, object] = {
    "id": "thread-1",
    "messages": [
        {
            "id": "message-1",
            "threadId": "thread-1",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Sender <sender@example.com>"},
                    {"name": "To", "value": "user@example.com, other@example.com"},
                    {"name": "Cc", "value": "cc-thread@example.com"},
                    {"name": "Subject", "value": "Plan"},
                    {"name": "Message-ID", "value": "<m1@example.com>"},
                    {"name": "References", "value": "<m0@example.com>"},
                ]
            },
        }
    ],
}
_MESSAGE: dict[str, object] = {
    "id": "message-1",
    "threadId": "thread-1",
    "payload": {
        "mimeType": "text/plain",
        "headers": [{"name": "From", "value": "sender@example.com"}, {"name": "Subject", "value": "Hi"}],
        "body": {"data": "SGVsbG8="},
    },
}


class GmailCallDAO(BaseModel):
    """One request observed at the local Gmail HTTP boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str = Field(description="HTTP method.")
    path: str = Field(description="Request path.")
    query: dict[str, str] = Field(description="Decoded query parameters.")
    body: Optional[dict[str, object]] = Field(description="JSON body for writes.")
    authorization: str = Field(description="Bearer header actually sent.")


class GmailWriteCaseDAO(BaseModel):
    """One outbound action case with its canonical inputs and expected confirmed headers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action_id: str = Field(description="Canonical Gmail tool name.")
    arguments: dict[str, object] = Field(description="Model-supplied tool arguments.")
    headers: dict[str, str] = Field(description="Exact From/To/Cc/Bcc/Subject shown and transmitted.")
    canonical_body: str = Field(description="Body after line-ending canonicalization.")
    extra_preview_lines: tuple[str, ...] = Field(description="Additional required target lines.")


_STANDALONE_HEADERS: dict[str, str] = {
    "From": _ACCOUNT,
    "To": "To Person <to@example.com>",
    "Cc": "cc@example.com",
    "Bcc": "bcc@example.com",
    "Subject": "Quarterly 日本",
}
_STANDALONE_ARGUMENTS: dict[str, object] = {
    "to": ["To Person <to@example.com>"],
    "cc": ["cc@example.com"],
    "bcc": ["bcc@example.com"],
    "subject": "Quarterly 日本",
    "body": "Line one 日本\r\nLine two",
}
WRITE_CASES: dict[str, GmailWriteCaseDAO] = {
    "draft": GmailWriteCaseDAO(
        action_id="gmail_create_draft",
        arguments=_STANDALONE_ARGUMENTS,
        headers=_STANDALONE_HEADERS,
        canonical_body="Line one 日本\nLine two",
        extra_preview_lines=("Create Gmail draft",),
    ),
    "send": GmailWriteCaseDAO(
        action_id="gmail_send_message",
        arguments=_STANDALONE_ARGUMENTS,
        headers=_STANDALONE_HEADERS,
        canonical_body="Line one 日本\nLine two",
        extra_preview_lines=("Send Gmail message",),
    ),
    "reply": GmailWriteCaseDAO(
        action_id="gmail_reply_to_thread",
        arguments={
            "thread_id": "thread-1",
            "reply_all": True,
            "bcc": ["bcc@example.com"],
            "body": "Reply 日本\r\nSecond line",
        },
        headers={
            "From": _ACCOUNT,
            "To": "Sender <sender@example.com>",
            "Cc": "other@example.com, cc-thread@example.com",
            "Bcc": "bcc@example.com",
            "Subject": "Re: Plan",
        },
        canonical_body="Reply 日本\nSecond line",
        extra_preview_lines=(
            "Reply to Gmail thread",
            "Thread ID: thread-1",
            "Reply To Message ID: message-1",
        ),
    ),
}


class LocalGmailServer:
    """Serve Gmail REST shapes and record every request; writes may fail or hold for cancellation."""

    def __init__(self, *, write_status: int = 200, hold_writes: bool = False) -> None:
        """Configure the write response and whether writes park until released."""
        self.calls: list[GmailCallDAO] = []
        self.write_dispatched: asyncio.Event = asyncio.Event()
        self.release_writes: asyncio.Event = asyncio.Event()
        self._write_status: int = write_status
        self._hold_writes: bool = hold_writes

    @property
    def writes(self) -> list[GmailCallDAO]:
        """Return the recorded POST requests only."""
        return [call for call in self.calls if call.method == "POST"]

    def application(self) -> web.Application:
        """Build the aiohttp application routing every Gmail path to this recorder."""
        application = web.Application()
        application.router.add_route("*", "/{path:.*}", self._handle)
        return application

    async def _handle(self, request: web.Request) -> web.Response:
        """Record, then answer like Gmail for the requested resource."""
        body: Optional[dict[str, object]] = await request.json() if request.method == "POST" else None
        self.calls.append(
            GmailCallDAO(
                method=request.method,
                path=request.path,
                query=dict(request.query),
                body=body,
                authorization=request.headers.get("Authorization", ""),
            )
        )
        if request.method == "POST":
            return await self._answer_write(path=request.path, body=body or {})
        if request.path.endswith("/messages"):
            return web.json_response({"messages": [{"id": "message-1", "threadId": "thread-1"}]})
        if "/threads/" in request.path:
            return web.json_response(_THREAD_METADATA)
        return web.json_response(_MESSAGE)

    async def _answer_write(self, *, path: str, body: Mapping[str, object]) -> web.Response:
        """Acknowledge, fail or park one write exactly as configured."""
        self.write_dispatched.set()
        if self._hold_writes:
            await self.release_writes.wait()
        if self._write_status != 200:
            return web.json_response({"error": "not acknowledged"}, status=self._write_status)
        if path.endswith("/drafts"):
            return web.json_response(
                {"id": "draft-1", "message": {"id": "message-d", "threadId": "thread-d"}}
            )
        return web.json_response(
            {"id": "message-s", "threadId": str(body.get("threadId") or "thread-s"), "labelIds": ["SENT"]}
        )


class ScriptedRefreshGmailAdapter(RecordingGmailAdapter):
    """Production Gmail adapter whose third-party token refresh replies are scripted."""

    def __init__(
        self, *, base_url: str, refresh_outcomes: Optional[list[RefreshResultDAO | ConnectorError]] = None
    ) -> None:
        """Retain ordered refresh outcomes; an empty script keeps the current credential."""
        super().__init__(base_url=base_url)
        self.refresh_count: int = 0
        self._refresh_outcomes: list[RefreshResultDAO | ConnectorError] = list(refresh_outcomes or [])

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Return or raise the next scripted Google refresh outcome."""
        self.refresh_count += 1
        if not self._refresh_outcomes:
            return RefreshResultDAO(credential=context.credential)
        outcome: RefreshResultDAO | ConnectorError = self._refresh_outcomes.pop(0)
        if isinstance(outcome, ConnectorError):
            raise outcome
        return outcome

    def script_refresh(self, *, outcome: RefreshResultDAO | ConnectorError) -> None:
        """Append one scripted Google refresh outcome."""
        self._refresh_outcomes.append(outcome)


def decode_wire_message(*, write: GmailCallDAO) -> EmailMessage:
    """Decode the exact base64url RFC 5322 bytes Gmail received."""
    payload: Mapping[str, object] = write.body or {}
    message_payload: object = payload.get("message", payload)
    assert isinstance(message_payload, Mapping)
    raw: object = message_payload.get("raw")
    assert isinstance(raw, str)
    decoded: bytes = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    return cast(EmailMessage, message_from_bytes(decoded, policy=email.policy.default))


def assert_wire_matches_confirmation(*, write: GmailCallDAO, case: GmailWriteCaseDAO) -> EmailMessage:
    """Prove transmitted headers and body equal the confirmed preview with no hidden mutation."""
    message: EmailMessage = decode_wire_message(write=write)
    assert {name: str(message[name]) for name in case.headers} == case.headers
    assert parsedate_to_datetime(str(message["Date"])).tzinfo is not None
    assert re.fullmatch(r"<\d+\.\d+\.\d+\.slo-[0-9a-f]{32}@example\.com>", str(message["Message-ID"]))
    wire_body: str = message.get_content().replace("\r\n", "\n")
    if not case.canonical_body.endswith("\n"):
        wire_body = wire_body.removesuffix("\n")
    assert wire_body == case.canonical_body
    return message


def required_preview_lines(*, case: GmailWriteCaseDAO) -> tuple[str, ...]:
    """List every target and body line the operator must see before approving."""
    return (
        *case.extra_preview_lines,
        *(f"{label}: {value}" for label, value in case.headers.items()),
        "Body Format: plain",
        *case.canonical_body.split("\n"),
    )


def audit_tuples(*, rows: list[AuditRowDAO]) -> list[tuple[str, str, str]]:
    """Project audit rows to (action, decision, outcome)."""
    return [(row.action_id, row.decision, row.outcome) for row in rows]


async def bound_tools(
    *, service: ConnectorService, gate_holder: ConfirmationGateHolder
) -> dict[str, BaseTool]:
    """Build the production connector tools for every active binding."""
    tools: list[BaseTool] = ConnectorToolFactory.build_active_tools(service=service, gate_holder=gate_holder)
    return {tool.name: tool for tool in tools}


@pytest.mark.parametrize("size", [(80, 24), (60, 15)])
@pytest.mark.parametrize("operation", ["draft", "send", "reply"])
async def test_gmail_write_modal_paints_full_preview_and_only_approval_posts_confirmed_mime(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], operation: str
) -> None:
    """Escape and Deny post nothing; Approve posts once with MIME identical to the painted preview."""
    case: GmailWriteCaseDAO = WRITE_CASES[operation]
    gmail: LocalGmailServer = LocalGmailServer()
    async with TestServer(gmail.application()) as server:
        adapter = ScriptedRefreshGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
        )
        decisions: tuple[ConfirmationDecision, ...] = ("escape", "deny", "approve")
        model = scripted_tool_turns(
            calls=[
                (case.action_id, dict(case.arguments), f"{operation}-{decision}") for decision in decisions
            ]
        )
        try:
            async with run_google_tui(
                workdir=tmp_path, service=service, model=model, size=size, monkeypatch=monkeypatch
            ) as journey:
                for decision in decisions:
                    await journey.submit_prompt(text=f"{decision} the {operation}")
                    screen = await journey.await_confirmation()
                    painted: str = await journey.painted_preview(screen=screen)
                    missing: list[str] = missing_painted_text(
                        painted=painted, expected=required_preview_lines(case=case)
                    )
                    assert missing == [], painted
                    await journey.settle(screen=screen, decision=decision)
                    if decision != "approve":
                        assert gmail.writes == []
        finally:
            await service.close()

    assert len(gmail.writes) == 1
    assert adapter.prepare_count_by_action == {case.action_id: 3}
    assert adapter.refresh_count == 0
    message: EmailMessage = assert_wire_matches_confirmation(write=gmail.writes[0], case=case)
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    assert audit_tuples(rows=rows) == [
        (case.action_id, "denied_user", "blocked"),
        (case.action_id, "denied_user", "blocked"),
        (case.action_id, "confirmed", "succeeded"),
    ]
    assert f'"client_message_id":"{message["Message-ID"]}"' in rows[-1].summary_redacted
    if operation == "reply":
        reply_body: Optional[dict[str, object]] = gmail.writes[0].body
        assert reply_body is not None and reply_body == {"raw": reply_body["raw"], "threadId": "thread-1"}
        assert str(message["In-Reply-To"]) == "<m1@example.com>"
        assert str(message["References"]).split() == ["<m0@example.com>", "<m1@example.com>"]
        assert [call.query.get("format") for call in gmail.calls if call.method == "GET"] == ["metadata"] * 3


@pytest.mark.parametrize("operation", ["draft", "send", "reply"])
@pytest.mark.parametrize(
    "rule", ["headless_confirm", "headless_allow", "oversized_confirm", "oversized_allow"]
)
async def test_gmail_write_headless_and_oversized_rules(*, tmp_path: Path, operation: str, rule: str) -> None:
    """Headless CONFIRM never prepares; the 65,536-char cap blocks only CONFIRM; ALLOW posts once."""
    case: GmailWriteCaseDAO = WRITE_CASES[operation]
    oversized: bool = rule.startswith("oversized")
    arguments: dict[str, object] = {**case.arguments, **({"body": _OVERSIZED_BODY} if oversized else {})}
    gate: ApprovingConfirmationGate = ApprovingConfirmationGate()
    gate_holder: ConfirmationGateHolder = ConfirmationGateHolder(
        gate=gate if rule == "oversized_confirm" else None
    )
    gmail: LocalGmailServer = LocalGmailServer()
    async with TestServer(gmail.application()) as server:
        adapter = ScriptedRefreshGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
        )
        try:
            if rule.endswith("allow"):
                await service.set_policy(
                    connector_id="gmail", action_id=case.action_id, mode=ActionPolicyMode.ALLOW
                )
            tools = await bound_tools(service=service, gate_holder=gate_holder)
            message: ToolMessage = await invoke_tool(
                tool=tools[case.action_id], tool_call_id=f"{operation}-{rule}", arguments=arguments
            )
        finally:
            await service.close()

    expected: dict[str, tuple[str, str, int, int]] = {
        "headless_confirm": ("denied_headless", "blocked", 0, 0),
        "headless_allow": ("allowed", "succeeded", 1, 1),
        "oversized_confirm": ("denied_oversized", "blocked", 1, 0),
        "oversized_allow": ("allowed", "succeeded", 1, 1),
    }
    decision, outcome, prepares, posts = expected[rule]
    assert message.status == ("success" if outcome == "succeeded" else "error")
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [(case.action_id, decision, outcome)]
    assert sum(adapter.prepare_count_by_action.values()) == prepares
    assert len(gmail.writes) == posts
    assert gate.requests == []
    metadata_reads: int = len([call for call in gmail.calls if call.method == "GET"])
    assert metadata_reads == (prepares if operation == "reply" else 0)
    if posts:
        wire_case: GmailWriteCaseDAO = case.model_copy(
            update={"canonical_body": _OVERSIZED_BODY if oversized else case.canonical_body}
        )
        assert_wire_matches_confirmation(write=gmail.writes[0], case=wire_case)


_SCHEMA_CASES: dict[str, tuple[dict[str, object], dict[str, object], dict[str, object]]] = {
    "gmail_search_messages": (
        {"query": "in:inbox", "unexpected": True},
        {"query": 5},
        {"query": "in:inbox\r\nBcc: evil@example.com"},
    ),
    "gmail_get_message": (
        {"message_id": "m1", "unexpected": 1},
        {"message_id": 7},
        {"message_id": "../evil"},
    ),
    "gmail_get_thread": (
        {"thread_id": "t1", "unexpected": 1},
        {"thread_id": ["t1"]},
        {"thread_id": "../evil"},
    ),
    "gmail_create_draft": (
        {"to": ["a@example.com"], "subject": "S", "body": "B", "unexpected": 1},
        {"to": "a@example.com", "subject": "S", "body": "B"},
        {"to": ["a@example.com, b@example.com"], "subject": "S", "body": "B"},
    ),
    "gmail_send_message": (
        {"to": ["a@example.com"], "subject": "S", "body": "B", "unexpected": 1},
        {"to": ["a@example.com"], "subject": "S", "body": 1},
        {"to": ["a@example.com"], "subject": "S\r\nBcc: evil@example.com", "body": "B"},
    ),
    "gmail_reply_to_thread": (
        {"thread_id": "thread-1", "body": "B", "unexpected": 1},
        {"thread_id": "thread-1", "body": "B", "reply_all": "yes"},
        {"thread_id": "../evil", "body": "B"},
    ),
}


@pytest.mark.parametrize("action_id", list(_SCHEMA_CASES))
@pytest.mark.parametrize("invalid", ["extra_argument", "wrong_type", "domain_guard"])
async def test_gmail_tool_rejects_invalid_arguments_without_provider_io(
    *, tmp_path: Path, action_id: str, invalid: str
) -> None:
    """Schema-invalid calls stop at the bound tool; DAO-only violations fail closed with 0 HTTP."""
    extra, wrong_type, domain_guard = _SCHEMA_CASES[action_id]
    arguments: dict[str, object] = {
        "extra_argument": extra,
        "wrong_type": wrong_type,
        "domain_guard": domain_guard,
    }[invalid]
    gate: ApprovingConfirmationGate = ApprovingConfirmationGate()
    gmail: LocalGmailServer = LocalGmailServer()
    async with TestServer(gmail.application()) as server:
        adapter = ScriptedRefreshGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
        )
        try:
            tools = await bound_tools(service=service, gate_holder=ConfirmationGateHolder(gate=gate))
            message: ToolMessage = await invoke_tool(
                tool=tools[action_id], tool_call_id=f"{action_id}-{invalid}", arguments=arguments
            )
        finally:
            await service.close()

    assert message.status == "error"
    assert gmail.calls == []
    assert gate.requests == []
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    if invalid != "domain_guard":
        assert rows == []
        assert adapter.prepare_count_by_action == {} and adapter.execute_contracts == []
        return
    assert [(row.action_id, row.outcome) for row in rows] == [(action_id, "failed")]
    assert "evil" not in rows[0].summary_redacted and "evil" not in str(message.content)
    if action_id in {"gmail_search_messages", "gmail_get_message", "gmail_get_thread"}:
        assert adapter.prepare_count_by_action == {}
        assert adapter.execute_contracts == [(action_id, True, False)]
        return
    assert adapter.prepare_count_by_action == {action_id: 1}
    assert adapter.execute_contracts == []


@pytest.mark.parametrize("operation", ["draft", "reply"])
@pytest.mark.parametrize("failure", ["server_error", "cancelled_after_dispatch"])
async def test_gmail_unacknowledged_write_posts_once_and_audits_uncertain_reconciliation(
    *, tmp_path: Path, operation: str, failure: str
) -> None:
    """Complete the send-only evidence for draft and reply: one POST, durable uncertain audit."""
    case: GmailWriteCaseDAO = WRITE_CASES[operation]
    gmail: LocalGmailServer = LocalGmailServer(
        write_status=503 if failure == "server_error" else 200,
        hold_writes=failure == "cancelled_after_dispatch",
    )
    async with TestServer(gmail.application()) as server:
        adapter = ScriptedRefreshGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
        )
        try:
            await service.set_policy(
                connector_id="gmail", action_id=case.action_id, mode=ActionPolicyMode.ALLOW
            )
            tools = await bound_tools(service=service, gate_holder=ConfirmationGateHolder())
            invocation: asyncio.Task[ToolMessage] = asyncio.create_task(
                invoke_tool(
                    tool=tools[case.action_id],
                    tool_call_id=f"{operation}-{failure}",
                    arguments=dict(case.arguments),
                )
            )
            if failure == "cancelled_after_dispatch":
                async with asyncio.timeout(5):
                    await gmail.write_dispatched.wait()
                invocation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await invocation
            else:
                message: ToolMessage = await invocation
                assert message.status == "error"
        finally:
            gmail.release_writes.set()
            await service.close()

    assert len(gmail.writes) == 1
    message_id: str = str(decode_wire_message(write=gmail.writes[0])["Message-ID"])
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    assert audit_tuples(rows=rows) == [(case.action_id, "allowed", "uncertain")]
    assert f'"client_message_id":"{message_id}"' in rows[0].summary_redacted
    if failure == "server_error":
        assert json.loads(str(message.content).removeprefix("Error: connector_action_failed: ")) == {
            "error_type": "GmailUncertainWriteError",
            "error_code": "uncertain_draft_outcome" if operation == "draft" else "uncertain_send_outcome",
            "outcome_uncertain": True,
            "reconciliation_ids": {"client_message_id": message_id},
            "verification_hint": (
                "Do not blindly resend; check Sent mail with gmail_search_messages "
                "using in:sent rfc822msgid:<id>, or check Drafts first."
            ),
        }


@pytest.mark.parametrize("change", ["token_only_refresh", "reduced_scope_refresh", "policy_denied"])
async def test_gmail_stage_b_change_keeps_token_only_approval_and_rejects_security_changes(
    *, tmp_path: Path, change: str
) -> None:
    """A token-only rotation during approval dispatches with the new token; security changes go stale."""
    gmail: LocalGmailServer = LocalGmailServer()
    async with TestServer(gmail.application()) as server:
        adapter = ScriptedRefreshGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        connection, credential = await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
        )
        rotated_credential = credential.model_copy(
            update={
                "access_token": "rotated-access-token",
                "credential_version": credential.credential_version + 1,
            }
        )
        adapter_outcome: RefreshResultDAO = RefreshResultDAO(
            credential=rotated_credential,
            granted_scopes=(GMAIL_SCOPE_READONLY,) if change == "reduced_scope_refresh" else None,
        )
        adapter.script_refresh(outcome=adapter_outcome)

        async def change_during_approval() -> None:
            """Publish the committed change while the operator decides."""
            if change == "policy_denied":
                await service.set_policy(
                    connector_id="gmail", action_id="gmail_send_message", mode=ActionPolicyMode.DENY
                )
                return
            await service.refresh(connector_id="gmail")

        gate = ApprovingConfirmationGate(before_approval=change_during_approval)
        try:
            tools = await bound_tools(service=service, gate_holder=ConfirmationGateHolder(gate=gate))
            message: ToolMessage = await invoke_tool(
                tool=tools["gmail_send_message"],
                tool_call_id=f"stage-b-{change}",
                arguments=dict(WRITE_CASES["send"].arguments),
            )
            stored, _stored_credential, _bindings = await repository.find_by_provider_full(
                provider_key="google"
            )
        finally:
            await service.close()

    assert len(gate.requests) == 1
    assert stored is not None
    if change == "token_only_refresh":
        assert message.status == "success"
        assert [write.authorization for write in gmail.writes] == ["Bearer rotated-access-token"]
        assert (stored.security_version, stored.credential_version) == (
            connection.security_version,
            connection.credential_version + 1,
        )
        assert audit_tuples(rows=read_audit_rows(repository=repository)) == [
            ("gmail_send_message", "confirmed", "succeeded")
        ]
        return
    assert message.status == "error"
    assert gmail.writes == []
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [
        ("gmail_send_message", "denied_stale", "blocked")
    ]
    if change == "reduced_scope_refresh":
        assert stored.security_version == connection.security_version + 1
        assert stored.granted_scopes == (GMAIL_SCOPE_READONLY,)


async def test_gmail_invalid_grant_before_dispatch_marks_reauth_required_and_scrubs_tokens(
    tmp_path: Path,
) -> None:
    """A stale token whose refresh is rejected sends no Gmail request and never echoes credentials."""
    gmail: LocalGmailServer = LocalGmailServer()
    async with TestServer(gmail.application()) as server:
        adapter = ScriptedRefreshGmailAdapter(
            base_url=str(server.make_url("/")).rstrip("/"),
            refresh_outcomes=[
                ConnectorReauthRequiredError("invalid_grant old-refresh-token old-access-token")
            ],
        )
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        try:
            tools = await bound_tools(service=service, gate_holder=ConfirmationGateHolder())
            message: ToolMessage = await invoke_tool(
                tool=tools["gmail_search_messages"],
                tool_call_id="stale-search",
                arguments={"query": "in:inbox"},
            )
            stored, _credential, _bindings = await repository.find_by_provider_full(provider_key="google")
        finally:
            await service.close()

    assert message.status == "error"
    assert gmail.calls == []
    assert adapter.refresh_count == 1
    assert stored is not None and stored.status is ConnectorStatus.REAUTH_REQUIRED
    rows: list[AuditRowDAO] = read_audit_rows(repository=repository)
    assert audit_tuples(rows=rows) == [("gmail_search_messages", "allowed", "failed")]
    for secret in ("old-refresh-token", "old-access-token"):
        assert secret not in str(message.content) and secret not in rows[0].summary_redacted


async def test_gmail_dispatch_unauthenticated_marks_shared_connection_reauth_required(tmp_path: Path) -> None:
    """112.a.2 §5.4: a post-dispatch 401 transitions the shared Google connection to reauth_required."""
    gmail: LocalGmailServer = LocalGmailServer()

    async def unauthenticated(_request: web.Request) -> web.Response:
        """Reject the admitted read credential."""
        return web.json_response({"error": "unauthenticated"}, status=401)

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", unauthenticated)
    async with TestServer(application) as server:
        adapter = ScriptedRefreshGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        connection, _credential = await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
        )
        try:
            tools = await bound_tools(service=service, gate_holder=ConfirmationGateHolder())
            message: ToolMessage = await invoke_tool(
                tool=tools["gmail_search_messages"],
                tool_call_id="unauthenticated",
                arguments={"query": "in:inbox"},
            )
            stored, _stored_credential, _bindings = await repository.find_by_provider_full(
                provider_key="google"
            )
        finally:
            await service.close()
    del gmail
    assert message.status == "error"
    assert stored is not None
    assert stored.status is ConnectorStatus.REAUTH_REQUIRED
    assert stored.security_version == connection.security_version + 1
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [
        ("gmail_search_messages", "allowed", "failed")
    ]
    assert '"error_type":"ConnectorReauthRequiredError","error_code":"invalid_grant"' in str(message.content)


async def test_gmail_uncertain_send_tool_message_tells_model_not_to_resend(tmp_path: Path) -> None:
    """112.a.3 §5.4/A7: the model-visible result carries the uncertain code, client_message_id and hint."""
    gmail: LocalGmailServer = LocalGmailServer(write_status=503)
    async with TestServer(gmail.application()) as server:
        adapter = ScriptedRefreshGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
        )
        try:
            await service.set_policy(
                connector_id="gmail", action_id="gmail_send_message", mode=ActionPolicyMode.ALLOW
            )
            tools = await bound_tools(service=service, gate_holder=ConfirmationGateHolder())
            message: ToolMessage = await invoke_tool(
                tool=tools["gmail_send_message"],
                tool_call_id="uncertain-send-guidance",
                arguments=dict(WRITE_CASES["send"].arguments),
            )
        finally:
            await service.close()

    message_id: str = str(decode_wire_message(write=gmail.writes[0])["Message-ID"])
    assert "uncertain_send_outcome" in str(message.content)
    assert message_id in str(message.content)
    assert "Do not blindly resend" in str(message.content)


_DRIVE_SCOPES: tuple[str, ...] = (SCOPE_DRIVE_FULL, SCOPE_DOCS_FULL)


@pytest.mark.parametrize("reconsenting_connector", ["google_drive_docs", "gmail"])
async def test_reduced_sibling_reconsent_denies_affected_sibling_actions_at_layer_one(
    *, tmp_path: Path, reconsenting_connector: str
) -> None:
    """DEFER-112-A2-002: a real reduced re-consent publishes only returned scopes and Layer 1 denies siblings.

    The sibling's tools stay bound; its affected actions fail with ``denied_scope`` despite local ALLOW
    and perform zero provider I/O, while actions still covered by the returned grant keep working.
    """
    returned_scopes: tuple[str, ...] = (
        (GMAIL_SCOPE_READONLY, *_DRIVE_SCOPES, GOOGLE_SCOPE_OPENID, GOOGLE_SCOPE_USERINFO_EMAIL)
        if reconsenting_connector == "google_drive_docs"
        else (*ALL_GMAIL_SCOPES, GOOGLE_SCOPE_OPENID, GOOGLE_SCOPE_USERINFO_EMAIL)
    )
    drive_calls: list[str] = []
    gmail: LocalGmailServer = LocalGmailServer()

    async def token(_request: web.Request) -> web.Response:
        """Return Google's granular-consent subset without a replacement refresh token."""
        return web.json_response(
            {"access_token": "reconsent-access-token", "expires_in": 3600, "scope": " ".join(returned_scopes)}
        )

    async def userinfo(_request: web.Request) -> web.Response:
        """Return the same verified Google subject."""
        return web.json_response({"sub": "google-subject", "email": _ACCOUNT, "email_verified": True})

    async def drive(request: web.Request) -> web.Response:
        """Record any forbidden Drive/Docs provider contact."""
        drive_calls.append(f"{request.method} {request.path}")
        return web.json_response({"files": []})

    auth_application = web.Application()
    auth_application.router.add_post("/token", token)
    auth_application.router.add_get("/userinfo", userinfo)
    drive_application = web.Application()
    drive_application.router.add_route("*", "/{path:.*}", drive)
    async with (
        TestServer(auth_application) as auth_server,
        TestServer(gmail.application()) as gmail_server,
        TestServer(drive_application) as drive_server,
        StubIdentityProvider() as provider,
    ):
        helper = GoogleAuthHelper(
            provider_registry=LocalGoogleProviderRegistry(base_url=provider.base_url),
            config=GoogleAuthClientConfigDAO(
                userinfo_url=str(auth_server.make_url("/userinfo")),
                token_url_override=str(auth_server.make_url("/token")),
            ),
            browser_host=BrowserHost(environment={}, platform="linux"),
        )
        gmail_adapter = GmailConnectorAdapter(
            google_auth=helper, base_url=str(gmail_server.make_url("/")).rstrip("/")
        )
        drive_base: str = str(drive_server.make_url("/")).rstrip("/")
        drive_adapter = GoogleDriveDocsConnectorAdapter(
            google_auth_helper=helper,
            api_client=GoogleDriveDocsAPIClient(drive_base_url=drive_base, docs_base_url=drive_base),
        )
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors",
            adapters={"gmail": gmail_adapter, "google_drive_docs": drive_adapter},
        )
        connection, _credential = await seed_google_connection(
            repository=repository,
            granted_scopes=(*ALL_GMAIL_SCOPES, *_DRIVE_SCOPES),
            cached_actions_by_connector={
                "gmail": gmail_adapter.actions(),
                "google_drive_docs": drive_adapter.actions(),
            },
        )
        try:
            await service.connect(
                request=ConnectRequestDAO(connector_id=reconsenting_connector, force_reauth=True),
                callbacks=RecordingGoogleCallbacks(),
            )
            denied_actions: tuple[str, ...] = (
                ("gmail_send_message", "gmail_create_draft", "gmail_reply_to_thread")
                if reconsenting_connector == "google_drive_docs"
                else ("google_drive_search_files", "google_docs_edit_document")
            )
            sibling: str = "gmail" if reconsenting_connector == "google_drive_docs" else "google_drive_docs"
            for action_id in denied_actions:
                await service.set_policy(
                    connector_id=sibling, action_id=action_id, mode=ActionPolicyMode.ALLOW
                )
            tools = await bound_tools(service=service, gate_holder=ConfirmationGateHolder())
            denied_arguments: dict[str, dict[str, object]] = {
                "gmail_send_message": dict(WRITE_CASES["send"].arguments),
                "gmail_create_draft": dict(WRITE_CASES["draft"].arguments),
                "gmail_reply_to_thread": {"thread_id": "thread-1", "body": "Never sent"},
                "google_drive_search_files": {"name_contains": "Notes"},
                "google_docs_edit_document": {
                    "document_id": "doc_1234567890",
                    "expected_revision_id": "revision-1",
                    "operations": [{"op": "append_text", "text": "never"}],
                },
            }
            denied_messages: list[ToolMessage] = [
                await invoke_tool(
                    tool=tools[action_id],
                    tool_call_id=f"denied-{action_id}",
                    arguments=denied_arguments[action_id],
                )
                for action_id in denied_actions
            ]
            retained: ToolMessage = await invoke_tool(
                tool=tools["gmail_search_messages"],
                tool_call_id="retained-read",
                arguments={"query": "in:inbox"},
            )
            stored, _stored_credential, bindings = await repository.find_by_provider_full(
                provider_key="google"
            )
        finally:
            await service.close()
            await gmail_adapter.close()
            await drive_adapter.close()
            await helper.close()

    assert stored is not None
    assert set(stored.granted_scopes) == set(returned_scopes)
    assert stored.security_version > connection.security_version
    assert {binding.connector_id for binding in bindings} == {"gmail", "google_drive_docs"}
    assert all(message.status == "error" for message in denied_messages)
    assert retained.status == "success"
    assert gmail.writes == []
    assert drive_calls == []
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [
        *((action_id, "denied_scope", "blocked") for action_id in denied_actions),
        ("gmail_search_messages", "allowed", "succeeded"),
    ]


def test_gmail_and_drive_adapter_descriptors_match_single_registry_defaults() -> None:
    """Registry pre-DB descriptors and adapter descriptors carry the exact operator-approved defaults."""
    registry: ConnectorRegistry = ConnectorRegistry()
    assert registry.get_builtin_descriptor(connector_id="gmail") == GmailConnectorAdapter().descriptor()
    assert (
        registry.get_builtin_descriptor(connector_id="google_drive_docs")
        == GoogleDriveDocsConnectorAdapter().descriptor()
    )
    assert GoogleDriveDocsConnectorAdapter().descriptor().default_scopes == (
        SCOPE_DRIVE_FULL,
        SCOPE_DOCS_FULL,
        GOOGLE_SCOPE_OPENID,
        GOOGLE_SCOPE_USERINFO_EMAIL,
    )


@pytest.mark.parametrize("mode", ["approve", "deny", "headless"])
async def test_gmail_read_confirm_policy_previews_in_slo_tui_and_fails_closed_headless(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A3(b): READ+CONFIRM prepares once with 0 HTTP, reads only after Approve, and never headless."""
    gmail: LocalGmailServer = LocalGmailServer()
    async with TestServer(gmail.application()) as server:
        adapter = ScriptedRefreshGmailAdapter(base_url=str(server.make_url("/")).rstrip("/"))
        service, repository = build_google_service(
            connectors_dir=tmp_path / "connectors", adapters={"gmail": adapter}
        )
        await seed_google_connection(
            repository=repository,
            granted_scopes=ALL_GMAIL_SCOPES,
            cached_actions_by_connector={"gmail": adapter.actions()},
        )
        await service.set_policy(
            connector_id="gmail", action_id="gmail_get_message", mode=ActionPolicyMode.CONFIRM
        )
        arguments: dict[str, object] = {"message_id": "message-1"}
        try:
            if mode == "headless":
                tools = await bound_tools(service=service, gate_holder=ConfirmationGateHolder())
                message: ToolMessage = await invoke_tool(
                    tool=tools["gmail_get_message"], tool_call_id="headless-read", arguments=arguments
                )
                assert message.status == "error"
            else:
                decision: ConfirmationDecision = "approve" if mode == "approve" else "deny"
                model = scripted_tool_turns(calls=[("gmail_get_message", arguments, f"read-{mode}")])
                async with run_google_tui(
                    workdir=tmp_path, service=service, model=model, size=(80, 24), monkeypatch=monkeypatch
                ) as journey:
                    await journey.submit_prompt(text="Read that message.")
                    screen = await journey.await_confirmation()
                    assert gmail.calls == []
                    painted: str = await journey.painted_preview(screen=screen)
                    expected: tuple[str, ...] = (
                        "Read Gmail message",
                        "Message ID: message-1",
                        "Max Body Chars: 16000",
                    )
                    assert missing_painted_text(painted=painted, expected=expected) == [], painted
                    await journey.settle(screen=screen, decision=decision)
        finally:
            await service.close()

    expected_rows: dict[str, tuple[str, str]] = {
        "approve": ("confirmed", "succeeded"),
        "deny": ("denied_user", "blocked"),
        "headless": ("denied_headless", "blocked"),
    }
    assert audit_tuples(rows=read_audit_rows(repository=repository)) == [
        ("gmail_get_message", *expected_rows[mode])
    ]
    assert adapter.prepare_count_by_action == ({} if mode == "headless" else {"gmail_get_message": 1})
    assert [(call.method, call.path, call.query.get("format")) for call in gmail.calls] == (
        [("GET", "/gmail/v1/users/me/messages/message-1", "full")] if mode == "approve" else []
    )
    assert adapter.execute_contracts == ([("gmail_get_message", False, True)] if mode == "approve" else [])
