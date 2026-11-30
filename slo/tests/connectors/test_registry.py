"""Inert adapter registry behavior contracts."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from src.connectors.dao import ConnectorAuthMethod, ConnectorDescriptorDAO, ConnectorTransportMode
from src.connectors.errors import ConnectorConfigError, ConnectorBlockedDecisionError
from tests.connectors._fakes import ActivatingConstructorConnector, NotAConnector
from src.connectors.registry import ConnectorRegistry


class InertConnector:
    """A zero-argument adapter whose construction performs no I/O."""

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Return this adapter's synthetic descriptor."""
        return ConnectorDescriptorDAO(
            connector_id="custom_test",
            display_name="Custom test",
            provider_key="custom_provider",
            supported_auth_methods=(ConnectorAuthMethod.OAUTH_PKCE,),
            default_transport_mode=ConnectorTransportMode.NATIVE,
        )

    def actions(self) -> tuple[()]:
        """Return no actions for the inert registry contract."""
        return ()

    async def authenticate(self, *, request: object, callbacks: object) -> object:
        """Satisfy only the structural runtime protocol surface."""
        raise NotImplementedError

    async def refresh(self, *, context: object) -> object:
        """Satisfy only the structural runtime protocol surface."""
        raise NotImplementedError

    async def revoke(self, *, context: object) -> None:
        """Satisfy only the structural runtime protocol surface."""
        raise NotImplementedError

    async def prepare_action(self, *, context: object, action_id: str, arguments: object) -> object:
        """Satisfy only the structural runtime protocol surface."""
        raise NotImplementedError

    async def execute(
        self,
        *,
        context: object,
        action_id: str,
        arguments: object = None,
        prepared_action: object = None,
    ) -> object:
        """Satisfy only the structural runtime protocol surface."""
        raise NotImplementedError

    async def close(self) -> None:
        """Satisfy only the structural runtime protocol surface."""
        return None


def test_registry_resolves_inert_custom_adapter_and_rejects_invalid_refs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Resolve a conforming inert adapter and safely reject invalid adapter references."""
    registry: ConnectorRegistry = ConnectorRegistry()
    adapter = registry.resolve(
        connector_id="custom_test", adapter_ref="tests.connectors.test_registry:InertConnector"
    )
    assert adapter.descriptor().connector_id == "custom_test"
    with pytest.raises(ConnectorConfigError, match="invalid_adapter_ref"):
        registry.resolve(connector_id="custom_test", adapter_ref="bad/path")
    with pytest.raises(ConnectorConfigError, match="adapter_descriptor_mismatch"):
        registry.resolve(connector_id="custom_test", adapter_ref="tests.connectors._fakes:NotAConnector")
    with pytest.raises(ConnectorConfigError, match="adapter_import_failed"):
        registry.resolve(connector_id="custom_test", adapter_ref="missing.module:InertConnector")
    activation_path: Path = tmp_path / "constructor-activated"
    monkeypatch.setenv("FAKE_CONNECTOR_ACTIVATION_PATH", str(activation_path))
    registry.resolve(
        connector_id="fake_oauth",
        adapter_ref="tests.connectors._fakes:ActivatingConstructorConnector",
    )
    assert activation_path.read_text(encoding="utf-8") == "constructed"
    with pytest.raises(ConnectorBlockedDecisionError):
        registry.resolve(connector_id="whatsapp_experimental")


def _mcp_binding_config(
    *, connector_id: str = "my_mcp", url: str = "http://127.0.0.1:9/mcp"
) -> dict[str, object]:
    """Return persisted generic MCP configuration exactly as connector_bindings.config_json stores it."""
    from src.connectors.mcp.adapter import McpBindingConfigDAO
    from src.connectors.mcp.client import McpServerConfigDAO

    return McpBindingConfigDAO(
        connector_id=connector_id,
        display_name="My MCP",
        server=McpServerConfigDAO(transport_mode="mcp_http", url=url),
        read_only_upstream_tools=("sample-read-item",),
    ).model_dump(mode="json")


def test_registry_registers_telegram_bot_as_visible_lazy_builtin() -> None:
    """Resolve the Bot API connector from the real registry without loading TDLib."""
    from src.connectors.adapters.telegram_bot.adapter import (
        TELEGRAM_BOT_DESCRIPTOR,
        TelegramBotConnectorAdapter,
    )

    registry: ConnectorRegistry = ConnectorRegistry()
    registered_descriptors: list[ConnectorDescriptorDAO] = registry.list_builtin_descriptors()

    assert TELEGRAM_BOT_DESCRIPTOR in registered_descriptors
    assert TELEGRAM_BOT_DESCRIPTOR.connector_id == "telegram_bot"
    assert TELEGRAM_BOT_DESCRIPTOR.display_name == "Telegram Bot"
    assert TELEGRAM_BOT_DESCRIPTOR.provider_key == "telegram_bot"
    assert TELEGRAM_BOT_DESCRIPTOR.default_scopes == ()
    assert "telegram_tdlib" not in registry.builtin_names()
    assert registry.get_builtin_descriptor(connector_id="telegram_bot") == TELEGRAM_BOT_DESCRIPTOR
    adapter = registry.resolve(connector_id="telegram_bot")
    assert isinstance(adapter, TelegramBotConnectorAdapter)
    assert adapter.descriptor() == TELEGRAM_BOT_DESCRIPTOR

    isolated_import: subprocess.CompletedProcess[str] = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import src.connectors.registry; "
            "assert 'src.connectors.adapters.telegram_bot.client' not in sys.modules; "
            "assert 'src.connectors.adapters.telegram_tdlib.transport' not in sys.modules",
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        check=False,
        text=True,
    )
    assert isolated_import.returncode == 0, isolated_import.stderr


def test_registry_keeps_hidden_tdlib_descriptor_and_adapter_for_legacy_rows() -> None:
    """Retain TDLib capability resolution for existing bindings, not new discovery."""
    from src.connectors.adapters.telegram_tdlib.adapter import (
        TelegramTdlibConnectorAdapter,
    )

    registry: ConnectorRegistry = ConnectorRegistry()

    assert "telegram_tdlib" not in registry.builtin_names()
    assert all(
        descriptor.connector_id != "telegram_tdlib" for descriptor in registry.list_builtin_descriptors()
    )
    legacy_descriptor = registry.get_builtin_descriptor(connector_id="telegram_tdlib")
    assert legacy_descriptor.connector_id == "telegram_tdlib"
    assert legacy_descriptor.provider_key == "telegram"
    assert legacy_descriptor.uses_local_session_dir
    assert registry.is_hidden_legacy_connector(connector_id="telegram_tdlib")
    adapter = registry.resolve(connector_id="telegram_tdlib")
    assert isinstance(adapter, TelegramTdlibConnectorAdapter)
    assert adapter.descriptor() == legacy_descriptor


def test_registry_configures_generic_mcp_adapter_before_descriptor_validation() -> None:
    """Reconstruct the inert MCP adapter from persisted config and fail closed on missing or unsafe config."""
    from src.connectors.errors import ConnectorSecurityError
    from src.connectors.mcp.adapter import MCP_ADAPTER_REF, GenericMcpConnectorAdapter

    from src.connectors.registry import GENERIC_MCP_ADAPTER_REF

    assert GENERIC_MCP_ADAPTER_REF == MCP_ADAPTER_REF
    registry: ConnectorRegistry = ConnectorRegistry()
    adapter = registry.resolve(
        connector_id="my_mcp", adapter_ref=MCP_ADAPTER_REF, config=_mcp_binding_config()
    )

    assert isinstance(adapter, GenericMcpConnectorAdapter)
    assert adapter.descriptor().connector_id == "my_mcp"
    assert adapter.descriptor().display_name == "My MCP"
    assert adapter.descriptor().default_transport_mode is ConnectorTransportMode.MCP_HTTP
    with pytest.raises(ConnectorConfigError, match="mcp_binding_config_missing"):
        registry.resolve(connector_id="my_mcp", adapter_ref=MCP_ADAPTER_REF)
    with pytest.raises(ConnectorConfigError, match="adapter_descriptor_mismatch"):
        registry.resolve(
            connector_id="my_mcp",
            adapter_ref=MCP_ADAPTER_REF,
            config=_mcp_binding_config(connector_id="other_mcp"),
        )
    with pytest.raises(ConnectorConfigError, match="mcp_binding_config_invalid"):
        registry.resolve(
            connector_id="my_mcp",
            adapter_ref=MCP_ADAPTER_REF,
            config={**_mcp_binding_config(), "unexpected": "field"},
        )
    unsafe_config: dict[str, object] = _mcp_binding_config()
    unsafe_config["server"] = {"transport_mode": "mcp_http", "url": "https://example.test/mcp?token=x"}
    with pytest.raises(ConnectorSecurityError):
        registry.resolve(connector_id="my_mcp", adapter_ref=MCP_ADAPTER_REF, config=unsafe_config)
    custom_adapter = registry.resolve(
        connector_id="custom_test",
        adapter_ref="tests.connectors.test_registry:InertConnector",
        config={"ignored": "for non-MCP adapters"},
    )
    assert custom_adapter.descriptor().connector_id == "custom_test"
