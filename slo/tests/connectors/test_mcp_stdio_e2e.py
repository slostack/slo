"""Final-only real stdio MCP subprocess smoke test (parent's e2e gate; not run during dispatches).

A9 through ``GenericMcpConnectorAdapter`` and ``ConnectorService.execute_action`` is BLOCKED on the
unauthenticated (``auth_mode="none"``) credential-model decision; until then this exercises the
real stdio child through ``McpConnectorClient`` only.
"""

from __future__ import annotations

import sys

import pytest

from src.connectors.dao import ConnectorActionClass
from src.connectors.mcp.client import McpConnectorClient, McpServerConfigDAO
from src.connectors.redactor import SecretRedactor


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_mcp_stdio_subprocess_roundtrip_and_teardown() -> None:
    """A real child process discovers and executes MCP tools then exits on client close."""
    secret: str = "stdio-conformance-secret-token"
    client: McpConnectorClient = McpConnectorClient(
        config=McpServerConfigDAO(
            transport_mode="mcp_stdio",
            command=sys.executable,
            args=("-m", "tests.connectors._mcp_conformance_server", "stdio"),
        ),
        secret_redactor=SecretRedactor(extra_raw_secrets=(secret,)),
    )
    try:
        action_specs = await client.list_actions(
            credential_version=1,
            access_token=secret,
            canonical_name_map={},
            read_only_upstream_tools=("sample-read-item",),
        )
        result = await client.call_tool(
            credential_version=1,
            access_token=secret,
            upstream_tool_name="sample-read-item",
            arguments={"item_id": "stdio-item"},
            action_class=ConnectorActionClass.READ,
        )
        action_classes: dict[str, ConnectorActionClass] = {
            spec.action_id: spec.action_class for spec in action_specs
        }
        assert action_classes["sample_read_item"] is ConnectorActionClass.READ
        assert action_classes["sample_create_item"] is ConnectorActionClass.MUTATING
        assert result.data["item_id"] == "stdio-item"
        assert secret not in client.stderr_text
    finally:
        await client.close()

    assert client.is_closed
