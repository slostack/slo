"""Permission precedence and scope decisions for connector authorization facts."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.connectors.dao import (
    ActionPolicyDAO,
    ActionPolicyMode,
    AuthorizationSnapshotFactsDAO,
    ConnectorActionClass,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorStatus,
    ConnectorTransportMode,
    ProviderConnectionDAO,
)
from src.connectors.permissions.evaluator import ConnectorPermissionEvaluator


def _authorization_facts(
    *,
    action_class: ConnectorActionClass,
    auth_method: ConnectorAuthMethod = ConnectorAuthMethod.OAUTH_PKCE,
    required_scopes: tuple[str, ...] = (),
    accepted_scope_sets: tuple[tuple[str, ...], ...] = (),
    granted_scopes: tuple[str, ...] = (),
    policies: tuple[ActionPolicyDAO, ...] = (),
) -> AuthorizationSnapshotFactsDAO:
    """Build a complete committed authorization snapshot for one action."""
    now: datetime = datetime.now(timezone.utc)
    connection_id: str = str(uuid4())
    return AuthorizationSnapshotFactsDAO(
        connection=ProviderConnectionDAO(
            connection_id=connection_id,
            provider_key="example_provider",
            account_label="Example account",
            account_subject="subject-1",
            auth_method=auth_method,
            status=ConnectorStatus.CONNECTED,
            granted_scopes=granted_scopes,
            created_at=now,
            updated_at=now,
        ),
        binding=ConnectorBindingDAO(
            connector_id="example_connector",
            connection_id=connection_id,
            transport_mode=ConnectorTransportMode.NATIVE,
            created_at=now,
            updated_at=now,
            cached_actions=(
                ConnectorActionSpecDAO(
                    action_id="example_action",
                    description="Read one example value.",
                    action_class=action_class,
                    required_scopes=required_scopes,
                    accepted_scope_sets=accepted_scope_sets,
                    input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
                ),
            ),
        ),
        action_spec=ConnectorActionSpecDAO(
            action_id="example_action",
            description="Read one example value.",
            action_class=action_class,
            required_scopes=required_scopes,
            accepted_scope_sets=accepted_scope_sets,
            input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        policies=policies,
    )


class TestConnectorPermissionEvaluator:
    """Exercise scope and policy precedence through the public evaluator."""

    def test_empty_scope_requirement_and_api_token_are_truthful(self) -> None:
        """Allow actions without scope requirements, including non-scoped tokens."""
        oauth_facts: AuthorizationSnapshotFactsDAO = _authorization_facts(
            action_class=ConnectorActionClass.READ
        )
        token_facts: AuthorizationSnapshotFactsDAO = _authorization_facts(
            action_class=ConnectorActionClass.READ,
            auth_method=ConnectorAuthMethod.API_TOKEN,
        )

        oauth_authorization = ConnectorPermissionEvaluator.evaluate(facts=oauth_facts)
        token_authorization = ConnectorPermissionEvaluator.evaluate(facts=token_facts)

        assert oauth_authorization.decision.outcome == "allowed"
        assert oauth_authorization.snapshot.authorization_fingerprint
        assert token_authorization.decision.outcome == "allowed"
        assert token_authorization.snapshot.granted_scopes == ()

    def test_scope_alternatives_and_exact_wildcard_default_precedence(self) -> None:
        """Match any complete accepted scope set and resolve the most-specific policy."""
        exact_policy: ActionPolicyDAO = ActionPolicyDAO(
            policy_id=str(uuid4()),
            connector_id="example_connector",
            action_id="example_action",
            mode=ActionPolicyMode.DENY,
            updated_at=datetime.now(timezone.utc),
        )
        wildcard_policy: ActionPolicyDAO = ActionPolicyDAO(
            policy_id=str(uuid4()),
            connector_id="example_connector",
            action_id="*read",
            mode=ActionPolicyMode.ALLOW,
            updated_at=datetime.now(timezone.utc),
        )
        facts: AuthorizationSnapshotFactsDAO = _authorization_facts(
            action_class=ConnectorActionClass.READ,
            accepted_scope_sets=(("mail.read", "mail.send"), ("drive.read",)),
            granted_scopes=("drive.read",),
            policies=(wildcard_policy, exact_policy),
        )

        authorization = ConnectorPermissionEvaluator.evaluate(facts=facts)

        assert authorization.decision.outcome == "denied_policy"
        assert authorization.snapshot.resolved_policy is ActionPolicyMode.DENY
        assert authorization.decision.missing_scopes == ()

    def test_missing_scopes_deny_even_when_local_policy_allows(self) -> None:
        """Keep Layer 1 scope denial ahead of an explicit local allow policy."""
        allow_policy: ActionPolicyDAO = ActionPolicyDAO(
            policy_id=str(uuid4()),
            connector_id="example_connector",
            action_id="example_action",
            mode=ActionPolicyMode.ALLOW,
            updated_at=datetime.now(timezone.utc),
        )
        facts: AuthorizationSnapshotFactsDAO = _authorization_facts(
            action_class=ConnectorActionClass.READ,
            required_scopes=("mail.read", "mail.send"),
            granted_scopes=("mail.read",),
            policies=(allow_policy,),
        )

        authorization = ConnectorPermissionEvaluator.evaluate(facts=facts)

        assert authorization.decision.outcome == "denied_scope"
        assert authorization.decision.missing_scopes == ("mail.send",)
        assert authorization.snapshot.resolved_policy is ActionPolicyMode.ALLOW

        denied_facts: AuthorizationSnapshotFactsDAO = _authorization_facts(
            action_class=ConnectorActionClass.READ,
            required_scopes=("mail.send",),
            granted_scopes=(),
            policies=(allow_policy.model_copy(update={"mode": ActionPolicyMode.DENY}),),
        )
        denied_authorization = ConnectorPermissionEvaluator.evaluate(facts=denied_facts)
        assert denied_authorization.decision.outcome == "denied_scope"
        assert denied_authorization.snapshot.resolved_policy is ActionPolicyMode.DENY
        policy_denied_facts: AuthorizationSnapshotFactsDAO = _authorization_facts(
            action_class=ConnectorActionClass.READ,
            required_scopes=("mail.read",),
            granted_scopes=("mail.read",),
            policies=(allow_policy.model_copy(update={"mode": ActionPolicyMode.DENY}),),
        )
        policy_denied_authorization = ConnectorPermissionEvaluator.evaluate(facts=policy_denied_facts)
        assert policy_denied_authorization.decision.outcome == "denied_policy"
        assert policy_denied_authorization.snapshot.resolved_policy is ActionPolicyMode.DENY

    @pytest.mark.parametrize(
        ("action_class", "expected_policy", "expected_outcome"),
        [
            (ConnectorActionClass.READ, ActionPolicyMode.ALLOW, "allowed"),
            (ConnectorActionClass.MUTATING, ActionPolicyMode.CONFIRM, "confirm_required"),
        ],
    )
    def test_default_policy_follows_action_class(
        self,
        action_class: ConnectorActionClass,
        expected_policy: ActionPolicyMode,
        expected_outcome: str,
    ) -> None:
        """Default to allow for reads and confirmation for mutations."""
        facts: AuthorizationSnapshotFactsDAO = _authorization_facts(action_class=action_class)

        authorization = ConnectorPermissionEvaluator.evaluate(facts=facts)

        assert authorization.decision.outcome == expected_outcome
        assert authorization.snapshot.resolved_policy is expected_policy

    def test_token_rotation_does_not_change_authorization_fingerprint(self) -> None:
        """Exclude credential generation from the security authorization fingerprint."""
        original_facts: AuthorizationSnapshotFactsDAO = _authorization_facts(
            action_class=ConnectorActionClass.READ,
            required_scopes=("mail.read",),
            granted_scopes=("mail.read",),
        )
        rotated_connection: ProviderConnectionDAO = original_facts.connection.model_copy(
            update={"credential_version": original_facts.connection.credential_version + 1}
        )
        rotated_facts: AuthorizationSnapshotFactsDAO = original_facts.model_copy(
            update={"connection": rotated_connection}
        )

        original_authorization = ConnectorPermissionEvaluator.evaluate(facts=original_facts)
        rotated_authorization = ConnectorPermissionEvaluator.evaluate(facts=rotated_facts)

        assert (
            original_authorization.snapshot.authorization_fingerprint
            == rotated_authorization.snapshot.authorization_fingerprint
        )
        assert (
            original_authorization.snapshot.credential_version
            != rotated_authorization.snapshot.credential_version
        )

    def test_scope_denial_fingerprint_tracks_exact_policy_precedence(self) -> None:
        """Keep resolved local policy in the fingerprint even when scope denial wins."""
        policy_time: datetime = datetime.now(timezone.utc)
        allow_policy: ActionPolicyDAO = ActionPolicyDAO(
            policy_id=str(uuid4()),
            connector_id="example_connector",
            action_id="example_action",
            mode=ActionPolicyMode.ALLOW,
            updated_at=policy_time,
        )
        deny_policy: ActionPolicyDAO = allow_policy.model_copy(update={"mode": ActionPolicyMode.DENY})
        allow_facts: AuthorizationSnapshotFactsDAO = _authorization_facts(
            action_class=ConnectorActionClass.READ,
            required_scopes=("mail.send",),
            granted_scopes=(),
            policies=(allow_policy,),
        )
        deny_facts: AuthorizationSnapshotFactsDAO = allow_facts.model_copy(
            update={"policies": (deny_policy,)}
        )

        allow_authorization = ConnectorPermissionEvaluator.evaluate(facts=allow_facts)
        deny_authorization = ConnectorPermissionEvaluator.evaluate(facts=deny_facts)

        assert allow_authorization.decision.outcome == "denied_scope"
        assert deny_authorization.decision.outcome == "denied_scope"
        assert allow_authorization.snapshot.resolved_policy is ActionPolicyMode.ALLOW
        assert deny_authorization.snapshot.resolved_policy is ActionPolicyMode.DENY
        assert (
            allow_authorization.snapshot.authorization_fingerprint
            != deny_authorization.snapshot.authorization_fingerprint
        )
