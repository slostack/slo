"""Single owner for connector scope checks, policy precedence and authorization fingerprints."""

from __future__ import annotations

import hashlib
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.connectors.dao import (
    ActionPolicyMode,
    AuthorizationSnapshotDAO,
    AuthorizationSnapshotFactsDAO,
    ConnectorActionClass,
    ConnectorAuthMethod,
    ConnectorStatus,
    canonical_json_bytes,
)

PermissionOutcome = Literal[
    "allowed",
    "confirm_required",
    "denied_policy",
    "denied_scope",
    "blocked_unavailable",
]


class PermissionDecisionDAO(BaseModel):
    """Explain the Layer 1 scope and Layer 2 local policy outcome."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    outcome: PermissionOutcome = Field(description="Scope and policy decision for this action.")
    resolved_policy: Optional[ActionPolicyMode] = Field(
        description="Policy selected by precedence, or absent when binding is unavailable."
    )
    missing_scopes: tuple[str, ...] = Field(
        default=(), description="Scopes missing from the first unsatisfied accepted scope set."
    )

    @model_validator(mode="after")
    def _require_missing_scopes_for_scope_denial(self) -> "PermissionDecisionDAO":
        """Require missing scopes only to be present for a scope-denial result."""
        if self.outcome == "denied_scope" and not self.missing_scopes:
            raise ValueError("denied_scope requires missing_scopes")
        if self.outcome != "denied_scope" and self.missing_scopes:
            raise ValueError("missing_scopes are valid only for denied_scope")
        return self


class EvaluatedAuthorizationDAO(BaseModel):
    """Pair one permission decision with the exact authorization snapshot it evaluated."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    decision: PermissionDecisionDAO = Field(description="Resolved scope and policy decision.")
    snapshot: AuthorizationSnapshotDAO = Field(
        description="Fingerprint and versions for these authorization facts."
    )


class ConnectorPermissionEvaluator:
    """Evaluate connector authorization facts without performing I/O or changing stored state."""

    @staticmethod
    def evaluate(*, facts: AuthorizationSnapshotFactsDAO) -> EvaluatedAuthorizationDAO:
        """Apply truthful scope checks, policy precedence and canonical snapshot fingerprinting.

        Args:
            facts (AuthorizationSnapshotFactsDAO): One consistent read of connection, binding, action and policies.

        Returns:
            EvaluatedAuthorizationDAO: The resolved decision and its immutable authorization snapshot.
        """
        accepted_scope_sets: tuple[tuple[str, ...], ...] = ConnectorPermissionEvaluator._accepted_scope_sets(
            facts=facts
        )
        decision: PermissionDecisionDAO = ConnectorPermissionEvaluator._evaluate_scope_and_policy(
            facts=facts,
            accepted_scope_sets=accepted_scope_sets,
        )
        resolved_policy: Optional[ActionPolicyMode] = decision.resolved_policy
        if resolved_policy is None and decision.outcome == "denied_scope":
            resolved_policy = ConnectorPermissionEvaluator._resolve_policy(
                facts=facts,
                action_class=facts.action_spec.action_class,
            )
        if resolved_policy is None and decision.outcome != "blocked_unavailable":
            resolved_policy = ConnectorPermissionEvaluator._default_policy(
                action_class=facts.action_spec.action_class
            )
        snapshot: AuthorizationSnapshotDAO = ConnectorPermissionEvaluator._build_snapshot(
            facts=facts, resolved_policy=resolved_policy
        )
        return EvaluatedAuthorizationDAO(decision=decision, snapshot=snapshot)

    @staticmethod
    def _accepted_scope_sets(*, facts: AuthorizationSnapshotFactsDAO) -> tuple[tuple[str, ...], ...]:
        """Return explicit alternatives or the one legacy cumulative scope set."""
        if facts.action_spec.accepted_scope_sets:
            return facts.action_spec.accepted_scope_sets
        if facts.action_spec.required_scopes:
            return (facts.action_spec.required_scopes,)
        return ()

    @staticmethod
    def _evaluate_scope_and_policy(
        *, facts: AuthorizationSnapshotFactsDAO, accepted_scope_sets: tuple[tuple[str, ...], ...]
    ) -> PermissionDecisionDAO:
        """Reject unavailable or out-of-scope facts before applying local policy."""
        if not facts.binding.enabled or facts.connection.status is not ConnectorStatus.CONNECTED:
            return PermissionDecisionDAO(outcome="blocked_unavailable", resolved_policy=None)
        if facts.connection.auth_method is not ConnectorAuthMethod.API_TOKEN and accepted_scope_sets:
            granted_scopes: set[str] = set(facts.connection.granted_scopes)
            if not any(set(scope_set).issubset(granted_scopes) for scope_set in accepted_scope_sets):
                missing_scopes: tuple[str, ...] = ConnectorPermissionEvaluator._missing_scopes(
                    accepted_scope_sets=accepted_scope_sets,
                    granted_scopes=granted_scopes,
                )
                return PermissionDecisionDAO(
                    outcome="denied_scope",
                    resolved_policy=None,
                    missing_scopes=missing_scopes,
                )
        resolved_policy: ActionPolicyMode = ConnectorPermissionEvaluator._resolve_policy(
            facts=facts,
            action_class=facts.action_spec.action_class,
        )
        outcome_by_policy: dict[ActionPolicyMode, PermissionOutcome] = {
            ActionPolicyMode.ALLOW: "allowed",
            ActionPolicyMode.CONFIRM: "confirm_required",
            ActionPolicyMode.DENY: "denied_policy",
        }
        return PermissionDecisionDAO(
            outcome=outcome_by_policy[resolved_policy],
            resolved_policy=resolved_policy,
        )

    @staticmethod
    def _missing_scopes(
        *, accepted_scope_sets: tuple[tuple[str, ...], ...], granted_scopes: set[str]
    ) -> tuple[str, ...]:
        """Report deterministic missing scopes from the first unsatisfied alternative."""
        return tuple(sorted(set(accepted_scope_sets[0]) - granted_scopes))

    @staticmethod
    def _resolve_policy(
        *, facts: AuthorizationSnapshotFactsDAO, action_class: ConnectorActionClass
    ) -> ActionPolicyMode:
        """Select exact, action-class wildcard, then action-class default policy."""
        policy_modes: dict[str, ActionPolicyMode] = {
            action_policy.action_id: action_policy.mode for action_policy in facts.policies
        }
        exact_policy: Optional[ActionPolicyMode] = policy_modes.get(facts.action_spec.action_id)
        if exact_policy is not None:
            return exact_policy
        wildcard_policy: Optional[ActionPolicyMode] = policy_modes.get(f"*{action_class.value}")
        if wildcard_policy is not None:
            return wildcard_policy
        return ConnectorPermissionEvaluator._default_policy(action_class=action_class)

    @staticmethod
    def _default_policy(*, action_class: ConnectorActionClass) -> ActionPolicyMode:
        """Choose allow for reads and confirmation for mutations."""
        if action_class is ConnectorActionClass.READ:
            return ActionPolicyMode.ALLOW
        return ActionPolicyMode.CONFIRM

    @staticmethod
    def _build_snapshot(
        *, facts: AuthorizationSnapshotFactsDAO, resolved_policy: Optional[ActionPolicyMode]
    ) -> AuthorizationSnapshotDAO:
        """Fingerprint security-relevant facts while excluding expiring credentials."""
        action_spec_sha256: str = hashlib.sha256(
            canonical_json_bytes(
                value=(
                    facts.action_spec.action_id,
                    facts.action_spec.upstream_tool_name,
                    facts.action_spec.action_class,
                    facts.action_spec.required_scopes,
                    facts.action_spec.accepted_scope_sets,
                    facts.action_spec.requires_preparation_read,
                    facts.action_spec.input_json_schema,
                )
            )
        ).hexdigest()
        authorization_values: tuple[object, ...] = (
            facts.binding.connector_id,
            facts.connection.connection_id,
            facts.connection.security_version,
            facts.binding.security_version,
            facts.connection.account_subject,
            facts.connection.account_label,
            facts.connection.status,
            facts.connection.auth_method,
            facts.connection.granted_scopes,
            facts.binding.transport_mode,
            facts.binding.enabled,
            resolved_policy,
            facts.action_spec.action_id,
            action_spec_sha256,
        )
        authorization_fingerprint: str = hashlib.sha256(
            canonical_json_bytes(value=authorization_values)
        ).hexdigest()
        snapshot: AuthorizationSnapshotDAO = AuthorizationSnapshotDAO(
            connector_id=facts.binding.connector_id,
            connection_id=facts.connection.connection_id,
            connection_security_version=facts.connection.security_version,
            binding_security_version=facts.binding.security_version,
            credential_version=facts.connection.credential_version,
            account_subject=facts.connection.account_subject,
            account_label=facts.connection.account_label,
            status=facts.connection.status,
            auth_method=facts.connection.auth_method,
            granted_scopes=facts.connection.granted_scopes,
            transport_mode=facts.binding.transport_mode,
            enabled=facts.binding.enabled,
            resolved_policy=resolved_policy,
            action_id=facts.action_spec.action_id,
            action_spec_sha256=action_spec_sha256,
            authorization_fingerprint=authorization_fingerprint,
        )
        return snapshot
