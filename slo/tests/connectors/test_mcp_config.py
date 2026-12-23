"""Behavior tests for secret-safe MCP server and persisted binding configuration."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from src.connectors.errors import ConnectorSecurityError
from src.connectors.mcp.adapter import McpBindingConfigDAO
from src.connectors.mcp.client import McpServerConfigDAO


def test_stdio_server_config_accepts_only_secret_free_transport_fields() -> None:
    """A stdio server keeps operator-selected command data but never embedded secrets."""
    server_config: McpServerConfigDAO = McpServerConfigDAO(
        transport_mode="mcp_stdio",
        command="python",
        args=("-m", "sample_server"),
        cwd="/tmp/mcp",
    )

    assert server_config.command == "python"
    assert server_config.args == ("-m", "sample_server")
    assert server_config.url is None


@pytest.mark.parametrize(
    "secret_flag",
    ("--token", "--api-key", "--password", "--client-secret", "--my-token=not-for-storage"),
)
def test_stdio_server_config_rejects_secret_flags_without_echoing_values(secret_flag: str) -> None:
    """Secret-bearing argv values are rejected with a safe typed error."""
    with pytest.raises(ConnectorSecurityError) as error:
        McpServerConfigDAO(
            transport_mode="mcp_stdio",
            command="mcp-server",
            args=(secret_flag,),
        )

    assert error.value.error_code == "secret_in_mcp_server_config"
    assert secret_flag not in str(error.value)


@pytest.mark.parametrize(
    "unsafe_url",
    (
        "http://remote.example/mcp",
        "https://user:password@example.test/mcp",
        "https://example.test/mcp?access_token=never-echo-this",
        "https://example.test/mcp?key=never-echo-this",
        "https://example.test/mcp#credential-fragment",
    ),
)
def test_http_server_config_rejects_unsafe_urls_without_echoing_input(unsafe_url: str) -> None:
    """Remote plaintext, URL credentials and credential-like query data never enter config."""
    with pytest.raises(ConnectorSecurityError) as error:
        McpServerConfigDAO(transport_mode="mcp_http", url=unsafe_url)

    assert error.value.error_code == "secret_in_mcp_server_config"
    assert unsafe_url not in str(error.value)
    assert "never-echo-this" not in str(error.value)


def test_http_server_config_allows_local_http_and_validates_transport_requirements() -> None:
    """Local conformance endpoints may use HTTP while incomplete transports fail validation."""
    server_config: McpServerConfigDAO = McpServerConfigDAO(
        transport_mode="mcp_http",
        url="http://127.0.0.1:8080/mcp?session=sample",
    )

    assert server_config.url == "http://127.0.0.1:8080/mcp?session=sample"
    with pytest.raises(ValidationError):
        McpServerConfigDAO(transport_mode="mcp_stdio")
    with pytest.raises(ValidationError):
        McpServerConfigDAO(transport_mode="mcp_http")


def test_binding_config_has_exact_persisted_fields_and_detached_defaults() -> None:
    """MCP bindings persist only server, policy-classification and naming metadata."""
    binding_config: McpBindingConfigDAO = McpBindingConfigDAO(
        connector_id="my_mcp",
        display_name="My MCP",
        server=McpServerConfigDAO(transport_mode="mcp_stdio", command="python"),
    )
    independent_binding: McpBindingConfigDAO = McpBindingConfigDAO(
        connector_id="other_mcp",
        display_name="Other MCP",
        server=McpServerConfigDAO(transport_mode="mcp_stdio", command="python"),
    )

    assert set(binding_config.model_fields) == {
        "connector_id",
        "display_name",
        "server",
        "auth_mode",
        "read_only_upstream_tools",
        "canonical_name_map",
        "accepted_scope_sets_by_action",
    }
    assert binding_config.auth_mode == "none"
    assert binding_config.read_only_upstream_tools == ()
    assert binding_config.canonical_name_map == {}
    assert independent_binding.canonical_name_map == {}


def test_with_auth_mode_changes_only_auth_mode_when_config_is_customised() -> None:
    """Switching auth mode keeps the port, name map, read-only tools, scope sets and display name."""
    customised_config: McpBindingConfigDAO = McpBindingConfigDAO(
        connector_id="my_server",
        display_name="My-Server",
        server=McpServerConfigDAO(
            transport_mode="mcp_http",
            url="https://example.test/mcp",
            oauth_redirect_port=8765,
            timeout_seconds=12.5,
        ),
        auth_mode="oauth_mcp",
        read_only_upstream_tools=("sample-read-item",),
        canonical_name_map={"sampleCreateItem": "create_item"},
        accepted_scope_sets_by_action={"create_item": (("items.write",),)},
    )

    switched_config: McpBindingConfigDAO = customised_config.with_auth_mode(auth_mode="none")

    assert switched_config is not customised_config
    assert switched_config.auth_mode == "none"
    assert switched_config.server.oauth_redirect_port == 8765
    assert switched_config.model_dump(mode="json") == {
        **customised_config.model_dump(mode="json"),
        "auth_mode": "none",
    }
    assert customised_config.auth_mode == "oauth_mcp"
