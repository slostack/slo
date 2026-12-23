"""Behavior tests for the generic MCP client using real local MCP boundaries."""

from __future__ import annotations

import asyncio

import json
import os
import socket
import sqlite3
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import pytest

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.dao import (
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorAuthMethod,
    ConnectRequestDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorConfigError,
    ConnectorReauthRequiredError,
    ConnectorScopeError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
    ConnectorUncertainWriteError,
)
from src.connectors.mcp.adapter import McpBindingConfigDAO
from src.connectors.registry import GENERIC_MCP_ADAPTER_REF
from src.connectors.mcp.client import McpConnectorClient, McpServerConfigDAO
from src.connectors.permissions.confirmation import (
    ActionConfirmationRequestDAO,
    ApprovalResultDAO,
    ConfirmationGateHolder,
)
from src.connectors.redactor import SecretRedactor
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from tests.connectors._mcp_conformance_server import EXPIRED_TOKEN, SERVER_ERROR_TOOL, McpConformanceServer


@pytest.mark.asyncio
async def test_http_discovery_maps_names_and_runtime_uses_passive_admitted_auth() -> None:
    """A local Streamable HTTP MCP peer discovers canonical names and makes exactly one tool call."""
    async with McpConformanceServer() as conformance_server:
        client: McpConnectorClient = McpConnectorClient(
            config=McpServerConfigDAO(transport_mode="mcp_http", url=conformance_server.url),
            secret_redactor=SecretRedactor(),
        )
        try:
            action_specs: tuple[ConnectorActionSpecDAO, ...] = await client.list_actions(
                credential_version=1,
                access_token="sample-admitted-token",
                canonical_name_map={},
                read_only_upstream_tools=("sample-read-item",),
            )
            action_spec_by_upstream_name: dict[Optional[str], ConnectorActionSpecDAO] = {
                action_spec.upstream_tool_name: action_spec for action_spec in action_specs
            }
            read_action: ConnectorActionSpecDAO = action_spec_by_upstream_name["sample-read-item"]
            create_action: ConnectorActionSpecDAO = action_spec_by_upstream_name["sampleCreateItem"]

            assert read_action.action_id == "sample_read_item"
            assert read_action.action_class is ConnectorActionClass.READ
            assert create_action.action_id == "sample_create_item"
            assert create_action.action_class is ConnectorActionClass.MUTATING
            result = await client.call_tool(
                credential_version=1,
                access_token="sample-admitted-token",
                upstream_tool_name="sample-read-item",
                arguments={"item_id": "item-1"},
                action_class=ConnectorActionClass.READ,
            )
        finally:
            await client.close()

    assert result.data["item_id"] == "item-1"
    assert conformance_server.tool_call_count == 1
    assert conformance_server.observed_authorization == ["Bearer sample-admitted-token"]


@pytest.mark.asyncio
async def test_runtime_http_auth_errors_are_typed_promptly_without_refresh_or_replay() -> None:
    """HTTP 401/403 on tools/call or initialize map to typed errors promptly, with no retry or replay."""
    async with McpConformanceServer() as conformance_server:
        client: McpConnectorClient = McpConnectorClient(
            config=McpServerConfigDAO(transport_mode="mcp_http", url=conformance_server.url),
            secret_redactor=SecretRedactor(),
        )
        try:
            for version, (access_token, expected_error) in enumerate(
                (
                    ("sample-http-401-token", ConnectorReauthRequiredError),
                    ("sample-http-403-token", ConnectorScopeError),
                    (EXPIRED_TOKEN, ConnectorReauthRequiredError),
                ),
                start=1,
            ):
                with pytest.raises(expected_error):
                    async with asyncio.timeout(5):
                        await client.call_tool(
                            credential_version=version,
                            access_token=access_token,
                            upstream_tool_name="sampleCreateItem",
                            arguments={"title": "forbidden"},
                            action_class=ConnectorActionClass.MUTATING,
                        )
        finally:
            await client.close()

    assert conformance_server.mutation_count == 0
    assert conformance_server.tool_call_count == 2


@pytest.mark.asyncio
async def test_transport_failure_after_dispatch_is_uncertain_for_mutation_and_plain_for_read() -> None:
    """A server failure after a recorded effect keeps write uncertainty and recovery handles; reads fail."""
    async with McpConformanceServer() as conformance_server:
        client: McpConnectorClient = McpConnectorClient(
            config=McpServerConfigDAO(transport_mode="mcp_http", url=conformance_server.url),
            secret_redactor=SecretRedactor(),
        )
        reconciliation_ids: dict[str, str] = {"request_ref": "ref-1"}
        try:
            with pytest.raises(ConnectorUncertainWriteError) as uncertain_error:
                async with asyncio.timeout(5):
                    await client.call_tool(
                        credential_version=1,
                        access_token="sample-admitted-token",
                        upstream_tool_name=SERVER_ERROR_TOOL,
                        arguments={"title": "maybe-written"},
                        action_class=ConnectorActionClass.MUTATING,
                        reconciliation_ids=reconciliation_ids,
                    )
            with pytest.raises(ConnectorTransportError) as read_error:
                async with asyncio.timeout(5):
                    await client.call_tool(
                        credential_version=2,
                        access_token="sample-admitted-token",
                        upstream_tool_name=SERVER_ERROR_TOOL,
                        arguments={"title": "read-only-probe"},
                        action_class=ConnectorActionClass.READ,
                    )
        finally:
            await client.close()

    assert getattr(uncertain_error.value, "reconciliation_ids") == {"request_ref": "ref-1"}
    assert not isinstance(read_error.value, ConnectorUncertainWriteError)
    assert conformance_server.tool_call_count == 2


@pytest.mark.asyncio
async def test_sdk_output_validation_needs_no_extra_post_effect_listing_and_data_is_not_an_error() -> None:
    """Output mismatch is classified from the SDK's own validation; successful data is never an error code."""
    async with McpConformanceServer() as conformance_server:
        client: McpConnectorClient = McpConnectorClient(
            config=McpServerConfigDAO(transport_mode="mcp_http", url=conformance_server.url),
            secret_redactor=SecretRedactor(),
        )
        try:
            with pytest.raises(ConnectorUncertainWriteError):
                await client.call_tool(
                    credential_version=1,
                    access_token="sample-admitted-token",
                    upstream_tool_name="sample-output-schema-mismatch",
                    arguments={},
                    action_class=ConnectorActionClass.MUTATING,
                )
            listings_after_mismatch: int = conformance_server.list_tools_count
            echoed = await client.call_tool(
                credential_version=1,
                access_token="sample-admitted-token",
                upstream_tool_name="sample-echo-structured",
                arguments={"error_code": "reauth_required"},
                action_class=ConnectorActionClass.READ,
            )
        finally:
            await client.close()

    assert listings_after_mismatch == 1
    assert echoed.data["error_code"] == "reauth_required"


@pytest.mark.asyncio
async def test_http_explicit_errors_output_mismatch_and_async_task_truthfulness() -> None:
    """MCP output mismatch is uncertain after mutation and accepted task handles stay partial."""
    async with McpConformanceServer() as conformance_server:
        client: McpConnectorClient = McpConnectorClient(
            config=McpServerConfigDAO(transport_mode="mcp_http", url=conformance_server.url),
            secret_redactor=SecretRedactor(),
        )
        try:
            with pytest.raises(ConnectorTransportError) as explicit_error:
                await client.call_tool(
                    credential_version=1,
                    access_token="sample-admitted-token",
                    upstream_tool_name="sample-unknown-error",
                    arguments={},
                    action_class=ConnectorActionClass.READ,
                )
            assert explicit_error.value.error_code == "mcp_tool_error"

            with pytest.raises(ConnectorReauthRequiredError):
                await client.call_tool(
                    credential_version=1,
                    access_token="sample-admitted-token",
                    upstream_tool_name="sample-reauth-error",
                    arguments={},
                    action_class=ConnectorActionClass.READ,
                )
            with pytest.raises(ConnectorScopeError):
                await client.call_tool(
                    credential_version=1,
                    access_token="sample-admitted-token",
                    upstream_tool_name="sample-scope-error",
                    arguments={},
                    action_class=ConnectorActionClass.READ,
                )

            with pytest.raises(ConnectorUncertainWriteError):
                await client.call_tool(
                    credential_version=1,
                    access_token="sample-admitted-token",
                    upstream_tool_name="sample-output-schema-mismatch",
                    arguments={},
                    action_class=ConnectorActionClass.MUTATING,
                )
            async_result = await client.call_tool(
                credential_version=1,
                access_token="sample-admitted-token",
                upstream_tool_name="sample-async-job",
                arguments={"title": "long running"},
                action_class=ConnectorActionClass.MUTATING,
            )
        finally:
            await client.close()

    assert conformance_server.mutation_count == 2
    assert async_result.is_async_task is True
    assert async_result.write_outcome == "partial"
    assert async_result.reconciliation_ids == {"task_id": "task-42"}


@pytest.mark.asyncio
async def test_http_schema_and_name_failures_are_bounded_and_fail_closed() -> None:
    """An unusable tool schema is skipped by name; canonical action collisions cannot be published."""
    async with McpConformanceServer(bad_schema=True) as conformance_server:
        client: McpConnectorClient = McpConnectorClient(
            config=McpServerConfigDAO(transport_mode="mcp_http", url=conformance_server.url),
            secret_redactor=SecretRedactor(),
        )
        try:
            action_specs = await client.list_actions(
                credential_version=1,
                access_token="sample-admitted-token",
                canonical_name_map={},
                read_only_upstream_tools=(),
            )
        finally:
            await client.close()
    assert "sample-bad-schema" not in {action_spec.upstream_tool_name for action_spec in action_specs}
    assert "sample-read-item" in {action_spec.upstream_tool_name for action_spec in action_specs}
    assert [skipped_tool.tool_name for skipped_tool in client.skipped_tools] == ["sample-bad-schema"]
    assert client.skipped_tools[0].reason == "allOf: [] should be non-empty"

    collision_client: McpConnectorClient = McpConnectorClient(
        config=McpServerConfigDAO(transport_mode="mcp_http", url="https://example.test/mcp"),
        secret_redactor=SecretRedactor(),
    )
    with pytest.raises(ConnectorConfigError) as collision_error:
        collision_client.normalize_action_names(
            upstream_tool_names=("sample-read-item", "sample_read_item"), canonical_name_map={}
        )
    assert collision_error.value.error_code == "duplicate_mcp_action_id"


@pytest.mark.asyncio
async def test_http_rotation_retains_old_generation_until_its_call_finishes() -> None:
    """A newer credential generation swaps transports but does not close its active predecessor."""
    async with McpConformanceServer(park_tool_name="sample-read-item") as conformance_server:
        client: McpConnectorClient = McpConnectorClient(
            config=McpServerConfigDAO(transport_mode="mcp_http", url=conformance_server.url),
            secret_redactor=SecretRedactor(),
        )
        old_generation_call = asyncio.create_task(
            client.call_tool(
                credential_version=1,
                access_token="sample-admitted-token",
                upstream_tool_name="sample-read-item",
                arguments={"item_id": "old-call"},
                action_class=ConnectorActionClass.READ,
            )
        )
        try:
            await conformance_server.wait_for_parked_tool_call()
            new_generation_result = await client.call_tool(
                credential_version=2,
                access_token="sample-rotated-token",
                upstream_tool_name="sample-read-item",
                arguments={"item_id": "new-call"},
                action_class=ConnectorActionClass.READ,
            )
            assert new_generation_result.data["item_id"] == "new-call"
            assert not old_generation_call.done()
            with pytest.raises(ConnectorStaleAuthorizationError):
                await client.call_tool(
                    credential_version=1,
                    access_token="stale-admitted-token",
                    upstream_tool_name="sample-read-item",
                    arguments={"item_id": "stale-call"},
                    action_class=ConnectorActionClass.READ,
                )
            conformance_server.release_parked_tool_call()
            old_generation_result = await old_generation_call
            assert old_generation_result.data["item_id"] == "old-call"
        finally:
            conformance_server.release_parked_tool_call()
            if not old_generation_call.done():
                old_generation_call.cancel()
                await old_generation_call
            await client.close()


@pytest.mark.asyncio
async def test_stdio_child_stderr_is_redacted_and_close_joins_process() -> None:
    """The real stdio conformance child writes no credentials to its retained stderr sink."""
    import sys

    secret: str = "stdio-conformance-secret-token"
    server_config: McpServerConfigDAO = McpServerConfigDAO(
        transport_mode="mcp_stdio",
        command=sys.executable,
        args=("-m", "tests.connectors._mcp_conformance_server", "stdio"),
    )
    client: McpConnectorClient = McpConnectorClient(
        config=server_config,
        secret_redactor=SecretRedactor(extra_raw_secrets=(secret,)),
    )
    result = await client.call_tool(
        credential_version=1,
        access_token=secret,
        upstream_tool_name="sample-read-item",
        arguments={"item_id": "stdio-item"},
        action_class=ConnectorActionClass.READ,
    )
    await client.close()
    stderr_text: str = client.stderr_text

    assert result.data["item_id"] == "stdio-item"
    assert secret not in stderr_text
    assert "[REDACTED]" in stderr_text
    assert client.is_closed


@pytest.mark.asyncio
async def test_client_close_cancels_and_joins_an_owned_inflight_call() -> None:
    """Closing a client settles calls and transport generations before returning."""
    async with McpConformanceServer(park_tool_name="sample-read-item") as conformance_server:
        client: McpConnectorClient = McpConnectorClient(
            config=McpServerConfigDAO(transport_mode="mcp_http", url=conformance_server.url),
            secret_redactor=SecretRedactor(),
        )
        active_call = asyncio.create_task(
            client.call_tool(
                credential_version=1,
                access_token="sample-admitted-token",
                upstream_tool_name="sample-read-item",
                arguments={"item_id": "parked"},
                action_class=ConnectorActionClass.READ,
            )
        )
        await conformance_server.wait_for_parked_tool_call()
        await client.close()
        with pytest.raises(asyncio.CancelledError):
            await active_call
        conformance_server.release_parked_tool_call()
        assert client.is_closed


_REPO_ROOT: Path = Path(__file__).resolve().parents[2]


class _ApprovingGate:
    """Operator stub that approves exactly the presented confirmation request."""

    is_interactive: bool = True

    def __init__(self) -> None:
        """Start with no presented requests."""
        self.approved_action_ids: list[str] = []

    async def request_approval(self, *, request: ActionConfirmationRequestDAO) -> ApprovalResultDAO:
        """Approve the exact request identity and digest that was presented."""
        self.approved_action_ids.append(request.action_id)
        return ApprovalResultDAO(
            confirmation_id=request.confirmation_id,
            tool_call_id=request.tool_call_id,
            payload_sha256=request.payload_sha256,
            authorization_fingerprint=request.authorization_fingerprint,
            approved=True,
            decision_reason="user_approved",
        )

    async def cancel_all(self, *, reason: str) -> None:
        """Hold no queued requests."""
        return None

    async def close(self) -> None:
        """Own no resources."""
        return None


async def _approve_in_browser(*, authorize_url: str) -> None:
    """Act as the operator's browser: open the authorize URL, then follow its loopback redirect."""
    async with httpx.AsyncClient(follow_redirects=False, timeout=10.0) as browser:
        authorize_response: httpx.Response = await browser.get(authorize_url)
        assert authorize_response.status_code in {302, 303, 307}, authorize_response.text
        callback_response: httpx.Response = await browser.get(authorize_response.headers["location"])
        assert callback_response.status_code == 200


async def _run_cli_oauth_connect(*, connectors_dir: Path, server_url: str) -> tuple[int, str]:
    """Run ``slo connect --mcp-auth oauth_mcp`` in its own OS process and approve its printed URL."""
    cli_process: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from src.cli.app import main; main()",
        "connect",
        "my_mcp",
        "--mcp-http",
        server_url,
        "--mcp-auth",
        "oauth_mcp",
        "--mcp-read-action",
        "sample-read-item",
        "--mcp-name-map",
        "sampleCreateItem=create_item",
        "--mcp-scope",
        "create_item=items.write",
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT), "SLO_CONNECTORS_DIR": str(connectors_dir)},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert cli_process.stdout is not None and cli_process.stderr is not None
    stdout_lines: list[str] = []
    try:
        async with asyncio.timeout(60.0):
            while not (line := (await cli_process.stdout.readline()).decode()).startswith("authorize_url: "):
                assert line, (await cli_process.stderr.read()).decode()
                stdout_lines.append(line)
            await _approve_in_browser(authorize_url=line.removeprefix("authorize_url: ").strip())
            remaining_stdout, stderr = await cli_process.communicate()
    finally:
        if cli_process.returncode is None:
            cli_process.kill()
            await cli_process.wait()
    return cli_process.returncode or 0, "".join(stdout_lines) + remaining_stdout.decode() + stderr.decode()


async def _execute(
    *,
    service: ConnectorService,
    action_id: str,
    arguments: dict[str, object],
    gate_holder: ConfirmationGateHolder,
) -> ConnectorActionResultDAO:
    """Dispatch one model-style action request through the fresh service."""
    return await service.execute_action(
        request=ConnectorActionRequestDAO(
            connector_id="my_mcp", action_id=action_id, tool_call_id=f"call-{action_id}", arguments=arguments
        ),
        gate_holder=gate_holder,
    )


@pytest.mark.asyncio
async def test_cli_generic_mcp_restart_passive_auth_rotation_and_partial_task(tmp_path: Path) -> None:
    """A real CLI OAuth DCR+PKCE connect persists; a fresh process binds, refreshes and dispatches passively."""
    connectors_dir: Path = tmp_path / "connectors"
    async with McpConformanceServer(oauth=True, first_access_token_lifetime_seconds=30) as conformance_server:
        authorization_server = conformance_server.authorization_server
        assert authorization_server is not None
        exit_code, cli_output = await _run_cli_oauth_connect(
            connectors_dir=connectors_dir, server_url=conformance_server.url
        )
        assert exit_code == 0, cli_output
        first_access_token: str = authorization_server.issued_access_tokens[0]
        assert first_access_token not in cli_output
        assert len(authorization_server.clients) == 1
        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            config_json, cached_actions_json = database.execute(
                "SELECT config_json, cached_actions_json FROM connector_bindings WHERE connector_id = 'my_mcp'"
            ).fetchone()
            (granted_scopes_json,) = database.execute(
                "SELECT granted_scopes_json FROM provider_connections"
            ).fetchone()
            (stored_extra_secrets_json,) = database.execute(
                "SELECT extra_secrets_json FROM provider_credentials"
            ).fetchone()
        assert json.loads(granted_scopes_json) == ["items.write"]
        assert first_access_token not in config_json + cached_actions_json + stored_extra_secrets_json
        stored_secret_keys: set[str] = set(json.loads(stored_extra_secrets_json))
        assert {"mcp_oauth_client_id", "mcp_oauth_token_endpoint"} <= stored_secret_keys
        assert stored_secret_keys <= {
            "mcp_oauth_client_id",
            "mcp_oauth_token_endpoint",
            "mcp_oauth_client_secret",
            "mcp_oauth_client_auth",
        }
        assert '"error_code"' in cached_actions_json and "[REDACTED]" not in cached_actions_json

        fresh_service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        approving_gate: _ApprovingGate = _ApprovingGate()
        gate_holder: ConfirmationGateHolder = ConfirmationGateHolder(gate=approving_gate)
        try:
            tool_names: set[str] = {
                tool.name
                for tool in ConnectorToolFactory.build_active_tools(
                    service=fresh_service, gate_holder=gate_holder
                )
            }
            assert {"my_mcp_sample_read_item", "my_mcp_create_item", "my_mcp_sample_async_job"} <= tool_names

            read_result: ConnectorActionResultDAO = await _execute(
                service=fresh_service,
                action_id="sample_read_item",
                arguments={"item_id": "item-9"},
                gate_holder=gate_holder,
            )
            rotated_access_token: str = authorization_server.issued_access_tokens[-1]
            create_result: ConnectorActionResultDAO = await _execute(
                service=fresh_service,
                action_id="create_item",
                arguments={"title": "new"},
                gate_holder=gate_holder,
            )
            async_result: ConnectorActionResultDAO = await _execute(
                service=fresh_service,
                action_id="sample_async_job",
                arguments={"title": "long"},
                gate_holder=gate_holder,
            )
            with pytest.raises(ConnectorUncertainWriteError):
                await _execute(
                    service=fresh_service,
                    action_id="sample_output_schema_mismatch",
                    arguments={},
                    gate_holder=gate_holder,
                )
        finally:
            await fresh_service.close()

        with sqlite3.connect(connectors_dir / "connectors.db") as database:
            (credential_version,) = database.execute(
                "SELECT credential_version FROM provider_connections"
            ).fetchone()
            audit_rows: list[tuple[str, str]] = database.execute(
                "SELECT action_id, outcome FROM action_audit_log ORDER BY created_at"
            ).fetchall()

    assert (read_result.connector_id, read_result.action_id, read_result.data["item_id"]) == (
        "my_mcp",
        "sample_read_item",
        "item-9",
    )
    assert create_result.write_outcome == "succeeded"
    assert async_result.write_outcome == "partial" and async_result.reconciliation_ids == {
        "task_id": "task-42"
    }
    assert approving_gate.approved_action_ids == [
        "create_item",
        "sample_async_job",
        "sample_output_schema_mismatch",
    ]
    assert authorization_server.refresh_grant_count == 1
    assert credential_version == 2
    assert len(authorization_server.clients) == 1
    assert conformance_server.observed_authorization == [f"Bearer {rotated_access_token}"] * 4
    assert rotated_access_token != first_access_token
    assert conformance_server.mutation_count == 3
    assert audit_rows == [
        ("sample_read_item", "succeeded"),
        ("create_item", "succeeded"),
        ("sample_async_job", "partial"),
        ("sample_output_schema_mismatch", "uncertain"),
    ]


class _BrowserCallbacks:
    """Operator stub whose browser either returns a tampered redirect or never returns."""

    def __init__(self, *, tamper_state: bool) -> None:
        """Choose the redirect behavior; record the presented loopback URI."""
        self._tamper_state: bool = tamper_state
        self.presented: asyncio.Event = asyncio.Event()
        self.redirect_uri: str = ""

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Follow the authorize redirect, optionally replacing state before reaching the loopback."""
        self.redirect_uri = presentation.redirect_uri
        self.presented.set()
        if not self._tamper_state:
            return
        async with httpx.AsyncClient(follow_redirects=False, timeout=10.0) as browser:
            location: str = (await browser.get(presentation.authorize_url)).headers["location"]
            parts = urlsplit(location)
            query: dict[str, str] = dict(parse_qsl(parts.query))
            tampered: str = parts._replace(query=urlencode({**query, "state": "attacker-state"})).geturl()
            await browser.get(tampered)

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """OAuth connect never prompts for a secret."""
        raise AssertionError("OAuth MCP connect must not prompt for a secret")

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """OAuth connect never prompts for text."""
        raise AssertionError("OAuth MCP connect must not prompt for text")

    async def wait_for_manual_response(self) -> str:
        """Never paste a manual redirect."""
        await asyncio.Future()
        raise AssertionError("unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper_state", [True, False], ids=["tampered_state", "operator_cancel"])
async def test_oauth_connect_rejects_tampered_redirect_or_cancel_and_persists_nothing(
    *, tmp_path: Path, tamper_state: bool
) -> None:
    """A mismatched callback raises a typed auth error; cancellation propagates; neither persists anything."""
    connectors_dir: Path = tmp_path / "connectors"
    async with McpConformanceServer(oauth=True) as conformance_server:
        binding_config: McpBindingConfigDAO = McpBindingConfigDAO(
            connector_id="my_mcp",
            display_name="My MCP",
            server=McpServerConfigDAO(
                transport_mode="mcp_http", url=conformance_server.url, oauth_redirect_port=0
            ),
            auth_mode="oauth_mcp",
        )
        service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        callbacks: _BrowserCallbacks = _BrowserCallbacks(tamper_state=tamper_state)
        connect_task: asyncio.Task[object] = asyncio.create_task(
            service.connect(
                request=ConnectRequestDAO(
                    connector_id="my_mcp",
                    adapter_reference=GENERIC_MCP_ADAPTER_REF,
                    auth_method=ConnectorAuthMethod.OAUTH_MCP,
                    config=binding_config.model_dump(mode="json"),
                ),
                callbacks=callbacks,
            )
        )
        try:
            async with asyncio.timeout(10):
                await callbacks.presented.wait()
                if tamper_state:
                    with pytest.raises(ConnectorAuthError) as auth_error:
                        await connect_task
                    assert auth_error.value.error_code == "mcp_oauth_callback_invalid"
                else:
                    connect_task.cancel()
                    settled, _pending = await asyncio.wait({connect_task}, timeout=5.0)
                    assert connect_task in settled and connect_task.cancelled()
        finally:
            await service.close()
        assert conformance_server.authorization_server is not None
        assert conformance_server.authorization_server.issued_access_tokens == []

    callback_port: int = int(urlsplit(callbacks.redirect_uri).port or 0)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as rebound_socket:
        rebound_socket.bind(("127.0.0.1", callback_port))
    database_path: Path = connectors_dir / "connectors.db"
    if database_path.exists():
        with sqlite3.connect(database_path) as database:
            assert database.execute("SELECT COUNT(*) FROM provider_credentials").fetchone() == (0,)
            assert database.execute("SELECT COUNT(*) FROM connector_bindings").fetchone() == (0,)
