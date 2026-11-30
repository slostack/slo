"""Prepared connector data integrity and dispatch-contract checks."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    ActionPolicyMode,
    ConnectorActionResultDAO,
    AdapterPreparedActionDAO,
    ConfirmationPreviewFieldDAO,
    ConnectorActionClass,
    PreparedActionDAO,
    canonical_json_bytes,
)
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorConfirmationOversizedError,
    ConnectorStaleAuthorizationError,
)
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService


def _prepared_action() -> PreparedActionDAO:
    """Build one service-shaped immutable prepared action for integrity checks."""
    preview: ActionConfirmationPreviewDAO = ActionConfirmationPreviewDAO(
        headline="Confirm the write",
        target_fields=(ConfirmationPreviewFieldDAO(label="Title", value="Example"),),
        total_chars=20,
        total_bytes=20,
    )
    prepared_arguments: str = '{"title":"Example"}'
    wire_plan: str = "{}"
    digest_values: tuple[object, ...] = (
        "gmail",
        "send_message",
        prepared_arguments,
        wire_plan,
        (),
        preview,
    )
    digest: str = hashlib.sha256(canonical_json_bytes(value=digest_values)).hexdigest()
    return PreparedActionDAO(
        connector_id="gmail",
        action_id="send_message",
        canonical_arguments_json=prepared_arguments,
        wire_plan_json=wire_plan,
        authorization_fingerprint="a" * 64,
        confirmation_preview=preview,
        audit_summary_redacted="Send one message",
        payload_sha256=digest,
    )


def test_prepared_action_digest_rejects_mutated_arguments() -> None:
    """Reject plan tampering before an adapter can use frozen wire data."""
    prepared_action: PreparedActionDAO = _prepared_action()
    prepared_action.verify_integrity()
    tampered_action: PreparedActionDAO = prepared_action.model_copy(
        update={"canonical_arguments_json": '{"title":"Changed"}'}
    )
    with pytest.raises(ConnectorStaleAuthorizationError, match="prepared_action_integrity_mismatch"):
        tampered_action.verify_integrity()


def test_dispatch_contract_requires_one_authoritative_argument_source() -> None:
    """Enforce raw read arguments versus an immutable prepared action."""
    prepared_action: PreparedActionDAO = _prepared_action()
    PreparedActionDAO.validate_dispatch_contract(
        action_class=ConnectorActionClass.READ,
        arguments={"query": "in:inbox"},
        prepared_action=None,
    )
    PreparedActionDAO.validate_dispatch_contract(
        action_class=ConnectorActionClass.MUTATING,
        arguments=None,
        prepared_action=prepared_action,
    )
    for dispatch_arguments, dispatch_prepared_action in (
        ({"title": "conflicting"}, prepared_action),
        (None, None),
    ):
        with pytest.raises(ConnectorConfigError):
            PreparedActionDAO.validate_dispatch_contract(
                action_class=ConnectorActionClass.READ,
                arguments=dispatch_arguments,
                prepared_action=dispatch_prepared_action,
            )
    with pytest.raises(ConnectorConfigError, match="prepared_action_required_for_mutating_action"):
        PreparedActionDAO.validate_dispatch_contract(
            action_class=ConnectorActionClass.MUTATING,
            arguments={"title": "unsafe"},
            prepared_action=None,
        )


def test_connector_action_request_requires_executor_call_identity() -> None:
    """Reject service calls that cannot bind a result to the emitted tool call."""
    with pytest.raises(ValueError):
        ConnectorActionRequestDAO(
            connector_id="gmail",
            action_id="send_message",
            tool_call_id="",
            arguments={},
        )


async def _session_write_service(
    *, tmp_path: Path, write_policy: ActionPolicyMode
) -> tuple[ConnectorService, Path]:
    """Seed the importable session adapter binding and set its write policy."""
    from tests.connectors.test_session_lifecycle import _seed_session_binding

    connectors_dir: Path = tmp_path / "connectors"
    await _seed_session_binding(connectors_dir=connectors_dir)
    service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
    await service.set_policy(connector_id="session_write", action_id="write_value", mode=write_policy)
    return service, connectors_dir


def _write_audit(*, connectors_dir: Path) -> list[tuple[str, str]]:
    """Read write-action audit decisions and outcomes in insertion order."""
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        return database.execute(
            "SELECT decision, outcome FROM action_audit_log WHERE action_id = 'write_value' ORDER BY rowid"
        ).fetchall()


async def test_oversized_confirm_preview_fails_closed_but_explicit_allow_prepares_once_and_executes(
    tmp_path: Path,
) -> None:
    """CONFIRM previews over 65,536 chars never reach the gate; explicit ALLOW still dispatches the plan."""
    from tests.connectors.test_session_lifecycle import ApprovingGate

    oversized_value: str = "x" * 70_000
    approving_gate: ApprovingGate = ApprovingGate()
    confirm_service, connectors_dir = await _session_write_service(
        tmp_path=tmp_path / "confirm", write_policy=ActionPolicyMode.CONFIRM
    )
    try:
        with pytest.raises(ConnectorConfirmationOversizedError):
            await confirm_service.execute_action(
                request=ConnectorActionRequestDAO(
                    connector_id="session_write",
                    action_id="write_value",
                    tool_call_id="call-oversized-confirm",
                    arguments={"value": oversized_value},
                ),
                gate_holder=ConfirmationGateHolder(gate=approving_gate),
            )
        assert approving_gate.requests == []
        assert _write_audit(connectors_dir=connectors_dir) == [("denied_oversized", "blocked")]
    finally:
        await confirm_service.close()

    allow_service, allow_dir = await _session_write_service(
        tmp_path=tmp_path / "allow", write_policy=ActionPolicyMode.ALLOW
    )
    try:
        allowed_result: ConnectorActionResultDAO = await allow_service.execute_action(
            request=ConnectorActionRequestDAO(
                connector_id="session_write",
                action_id="write_value",
                tool_call_id="call-oversized-allow",
                arguments={"value": oversized_value},
            )
        )
        assert allowed_result.data == {"dispatched": {"value": oversized_value}}
        assert _write_audit(connectors_dir=allow_dir) == [("allowed", "succeeded")]
    finally:
        await allow_service.close()


async def test_preview_counters_and_oversized_cap_are_recomputed_after_redaction(tmp_path: Path) -> None:
    """A secret-inflated preview becomes confirmable after redaction and shows only recomputed counts."""
    from tests.connectors.test_session_lifecycle import ApprovingGate

    secret_inflated_value: str = "session-lifecycle-secret" * 3_000
    approving_gate: ApprovingGate = ApprovingGate()
    service, connectors_dir = await _session_write_service(
        tmp_path=tmp_path, write_policy=ActionPolicyMode.CONFIRM
    )
    try:
        await service.execute_action(
            request=ConnectorActionRequestDAO(
                connector_id="session_write",
                action_id="write_value",
                tool_call_id="call-redacted-preview",
                arguments={"value": secret_inflated_value},
            ),
            gate_holder=ConfirmationGateHolder(gate=approving_gate),
        )
        displayed_preview = approving_gate.requests[0].preview
        assert len(f"Write {secret_inflated_value}") > 65_536
        assert "session-lifecycle-secret" not in displayed_preview.headline
        assert displayed_preview.total_chars == len(displayed_preview.headline)
        assert displayed_preview.total_bytes == len(displayed_preview.headline.encode("utf-8"))
        assert displayed_preview.total_chars <= 65_536
        assert displayed_preview.is_oversized is False
        assert _write_audit(connectors_dir=connectors_dir) == [("confirmed", "succeeded")]
    finally:
        await service.close()
