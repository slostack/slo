"""Pure connector descriptor registry and inert custom adapter reconstruction."""

from __future__ import annotations

import importlib
import os
import re
import sys
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import Optional

from src.connectors.dao import ConnectorAuthMethod, ConnectorDescriptorDAO, ConnectorTransportMode
from src.connectors.errors import (
    ConnectorBlockedDecisionError,
    ConnectorConfigError,
    UnknownConnectorError,
)
from src.connectors.protocol import ConnectorAdapter

_ADAPTER_REF_RE: re.Pattern[str] = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]*:[A-Z][a-zA-Z0-9_]*$")
GENERIC_MCP_ADAPTER_REF: str = "src.connectors.mcp.adapter:GenericMcpConnectorAdapter"
_BUILTIN_DESCRIPTORS: dict[str, ConnectorDescriptorDAO] = {
    "gmail": ConnectorDescriptorDAO(
        connector_id="gmail",
        display_name="Gmail",
        provider_key="google",
        supported_auth_methods=(ConnectorAuthMethod.OAUTH_PKCE,),
        default_transport_mode=ConnectorTransportMode.NATIVE,
        default_scopes=(
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
            "https://www.googleapis.com/auth/gmail.send",
        ),
    ),
    "google_drive_docs": ConnectorDescriptorDAO(
        connector_id="google_drive_docs",
        display_name="Google Drive & Docs",
        provider_key="google",
        supported_auth_methods=(ConnectorAuthMethod.OAUTH_PKCE,),
        default_transport_mode=ConnectorTransportMode.NATIVE,
        default_scopes=(
            "https://www.googleapis.com/auth/drive",
            "https://www.googleapis.com/auth/documents",
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
        ),
    ),
    "telegram_bot": ConnectorDescriptorDAO(
        connector_id="telegram_bot",
        display_name="Telegram Bot",
        provider_key="telegram_bot",
        supported_auth_methods=(ConnectorAuthMethod.API_TOKEN,),
        default_transport_mode=ConnectorTransportMode.NATIVE,
        default_scopes=(),
    ),
    "whatsapp_experimental": ConnectorDescriptorDAO(
        connector_id="whatsapp_experimental",
        display_name="WhatsApp Experimental",
        provider_key="whatsapp_experimental",
        supported_auth_methods=(ConnectorAuthMethod.EXPERIMENTAL_QR,),
        default_transport_mode=ConnectorTransportMode.NATIVE,
        is_experimental=True,
        experimental_env_var="SLO_CONNECTOR_WHATSAPP_EXPERIMENTAL",
        blocked_decision_id="overview.open_decision_2",
        uses_local_session_dir=True,
    ),
}

# Kept addressable for stored bindings, but omitted from new connection discovery.
_HIDDEN_LEGACY_DESCRIPTORS: dict[str, ConnectorDescriptorDAO] = {
    "telegram_tdlib": ConnectorDescriptorDAO(
        connector_id="telegram_tdlib",
        display_name="Telegram",
        provider_key="telegram",
        supported_auth_methods=(ConnectorAuthMethod.TDLIB_PHONE,),
        default_transport_mode=ConnectorTransportMode.NATIVE,
        default_scopes=("telegram.read", "telegram.send"),
        uses_local_session_dir=True,
        required_config_keys=("SLO_TELEGRAM_TDLIB_API_ID", "SLO_TELEGRAM_TDLIB_API_HASH"),
    ),
}


def _build_gmail_adapter() -> ConnectorAdapter:
    """Import Gmail only when an eligible caller requests an adapter."""
    from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter

    return GmailConnectorAdapter()


def _build_google_drive_docs_adapter() -> ConnectorAdapter:
    """Import Drive/Docs only when an eligible caller requests its adapter."""
    from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter

    return GoogleDriveDocsConnectorAdapter()


def _build_telegram_tdlib_adapter() -> ConnectorAdapter:
    """Import TDLib only when an eligible caller requests its adapter."""
    from src.connectors.adapters.telegram_tdlib.adapter import TelegramTdlibConnectorAdapter

    return TelegramTdlibConnectorAdapter()


def _build_telegram_bot_adapter() -> ConnectorAdapter:
    """Import Telegram Bot API support only when an eligible caller requests its adapter."""
    from src.connectors.adapters.telegram_bot.adapter import TelegramBotConnectorAdapter

    return TelegramBotConnectorAdapter()


_BUILTIN_ADAPTER_FACTORIES: dict[str, Callable[[], ConnectorAdapter]] = {
    "gmail": _build_gmail_adapter,
    "google_drive_docs": _build_google_drive_docs_adapter,
    "telegram_tdlib": _build_telegram_tdlib_adapter,
    "telegram_bot": _build_telegram_bot_adapter,
}


class ConnectorRegistry:
    """Resolve built-in descriptors and adapters; custom factories inject provider HTTP at its boundary."""

    def __init__(
        self,
        *,
        telegram_bot_adapter_factory: Optional[Callable[[], ConnectorAdapter]] = None,
    ) -> None:
        """Retain one optional Bot adapter factory for service and external-HTTP composition.

        Args:
            telegram_bot_adapter_factory (Optional[Callable[[], ConnectorAdapter]]):
                Factory for the Bot API client; defaults to the production adapter.
        """
        self._telegram_bot_adapter_factory: Optional[Callable[[], ConnectorAdapter]] = (
            telegram_bot_adapter_factory
        )

    def builtin_names(self) -> tuple[str, ...]:
        """Return only connectors offered to new connection discovery."""
        return tuple(sorted(_BUILTIN_DESCRIPTORS))

    def is_hidden_legacy_connector(self, *, connector_id: str) -> bool:
        """Return whether an existing connector must remain resolvable but unavailable for new connects."""
        return connector_id in _HIDDEN_LEGACY_DESCRIPTORS

    def is_reserved_identifier(self, *, identifier: str) -> bool:
        """Return whether an identifier names a built-in or hidden legacy connector or one of their provider keys.

        An MCP server's provider key equals its connector id, so a reserved provider key (for example
        ``google``) would collide with a built-in connection and is reserved too.

        Args:
            identifier (str): Candidate connector id.

        Returns:
            bool: True when the identifier must not name a custom connector.
        """
        all_descriptors: tuple[ConnectorDescriptorDAO, ...] = (
            *_BUILTIN_DESCRIPTORS.values(),
            *_HIDDEN_LEGACY_DESCRIPTORS.values(),
        )
        return any(
            identifier in (descriptor.connector_id, descriptor.provider_key) for descriptor in all_descriptors
        )

    def get_builtin_descriptor(self, *, connector_id: str) -> ConnectorDescriptorDAO:
        """Return one pure built-in descriptor or reject an unknown identifier."""
        descriptor: Optional[ConnectorDescriptorDAO] = _BUILTIN_DESCRIPTORS.get(
            connector_id, _HIDDEN_LEGACY_DESCRIPTORS.get(connector_id)
        )
        if descriptor is None:
            raise UnknownConnectorError("unknown_connector")
        return descriptor

    def list_builtin_descriptors(self) -> list[ConnectorDescriptorDAO]:
        """Return built-in connector descriptors in stable identifier order."""
        return [_BUILTIN_DESCRIPTORS[connector_id] for connector_id in self.builtin_names()]

    def resolve(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str] = None,
        config: Optional[Mapping[str, object]] = None,
    ) -> ConnectorAdapter:
        """Build an inert adapter after pure eligibility of any built-in descriptor.

        The generic MCP adapter is configured from its persisted binding config before its
        descriptor is validated; every other adapter ignores ``config``.

        Args:
            connector_id (str): Canonical connector identifier expected from the adapter.
            adapter_ref (Optional[str]): Trusted module:class import path. Defaults to ``None``.
            config (Optional[Mapping[str, object]]): Secret-free binding config. Defaults to ``None``.

        Raises:
            ConnectorBlockedDecisionError: A built-in is blocked by an unresolved decision.
            ConnectorConfigError: The reference, import, constructor or adapter descriptor is invalid.
            UnknownConnectorError: No built-in or custom adapter reference exists.
        """
        descriptor: Optional[ConnectorDescriptorDAO] = _BUILTIN_DESCRIPTORS.get(
            connector_id, _HIDDEN_LEGACY_DESCRIPTORS.get(connector_id)
        )
        if descriptor is not None:
            if descriptor.blocked_decision_id is not None:
                raise ConnectorBlockedDecisionError(descriptor.blocked_decision_id)
            factory: Optional[Callable[[], ConnectorAdapter]] = (
                self._telegram_bot_adapter_factory
                if connector_id == "telegram_bot" and self._telegram_bot_adapter_factory is not None
                else _BUILTIN_ADAPTER_FACTORIES.get(connector_id)
            )
            if factory is None:
                raise UnknownConnectorError("unknown_connector")
            adapter: ConnectorAdapter = factory()
            self._ensure_connector_adapter(adapter=adapter, connector_id=connector_id)
            return adapter
        return self.resolve_custom_adapter(connector_id=connector_id, adapter_ref=adapter_ref, config=config)

    def resolve_custom_adapter(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str],
        config: Optional[Mapping[str, object]] = None,
    ) -> ConnectorAdapter:
        """Build the inert adapter a reference names, never a built-in that shares the connector id.

        Used by ``resolve`` for non-built-in ids, and directly when a caller must judge a request by the
        adapter it asked for (for example the supported auth methods of a new pending binding, checked
        before the reserved-id rule). No network I/O.

        Args:
            connector_id (str): Connector identifier the adapter descriptor must declare.
            adapter_ref (Optional[str]): Trusted module:class import path.
            config (Optional[Mapping[str, object]]): Secret-free binding config; only the generic MCP
                adapter reads it. Defaults to ``None``.

        Returns:
            ConnectorAdapter: The configured inert adapter.

        Raises:
            ConnectorConfigError: The reference, import, constructor or adapter descriptor is invalid.
            ConnectorSecurityError: The generic MCP config embeds credential-bearing settings.
            UnknownConnectorError: ``adapter_ref`` is ``None``.
        """
        if adapter_ref is None:
            raise UnknownConnectorError("unknown_connector")
        adapter_class: type[object] = self._import_adapter_class(adapter_ref=adapter_ref)
        adapter: ConnectorAdapter = self._build_inert_adapter(adapter_class=adapter_class)
        if adapter_ref == GENERIC_MCP_ADAPTER_REF:
            self._configure_generic_mcp_adapter(adapter=adapter, config=config)
        self._ensure_connector_adapter(adapter=adapter, connector_id=connector_id)
        return adapter

    @staticmethod
    def _configure_generic_mcp_adapter(
        *, adapter: ConnectorAdapter, config: Optional[Mapping[str, object]]
    ) -> None:
        """Attach validated persisted MCP binding config to the freshly built inert adapter.

        Raises:
            ConnectorConfigError: Config is absent, malformed or the adapter is not the generic MCP adapter.
            ConnectorSecurityError: Config embeds credential-bearing transport settings.
        """
        from pydantic import ValidationError

        from src.connectors.mcp.adapter import GenericMcpConnectorAdapter, McpBindingConfigDAO

        if config is None:
            raise ConnectorConfigError("mcp_binding_config_missing")
        if not isinstance(adapter, GenericMcpConnectorAdapter):
            raise ConnectorConfigError("adapter_descriptor_mismatch")
        try:
            binding_config: McpBindingConfigDAO = McpBindingConfigDAO.model_validate(dict(config))
        except ValidationError:
            raise ConnectorConfigError("mcp_binding_config_invalid") from None
        adapter.configure_from_binding(binding_config=binding_config)

    @staticmethod
    def _import_adapter_class(*, adapter_ref: str) -> type[object]:
        """Import a validated ``module:Class`` reference, appending cwd for app-local modules."""
        if not _ADAPTER_REF_RE.fullmatch(adapter_ref):
            raise ConnectorConfigError("invalid_adapter_ref")
        module_name, class_name = adapter_ref.split(":", maxsplit=1)
        if os.getcwd() not in sys.path:
            sys.path.append(os.getcwd())
        try:
            module: ModuleType = importlib.import_module(module_name)
            adapter_class: object = getattr(module, class_name)
        except Exception:
            raise ConnectorConfigError("adapter_import_failed") from None
        if not isinstance(adapter_class, type):
            raise ConnectorConfigError("adapter_import_failed")
        return adapter_class

    @staticmethod
    def _build_inert_adapter(*, adapter_class: type[object]) -> ConnectorAdapter:
        """Instantiate an adapter with its required inert zero-argument constructor."""
        try:
            adapter_instance: object = adapter_class()
        except Exception:
            raise ConnectorConfigError("adapter_constructor_failed") from None
        if not isinstance(adapter_instance, ConnectorAdapter):
            raise ConnectorConfigError("adapter_descriptor_mismatch")
        return adapter_instance

    @staticmethod
    def _ensure_connector_adapter(*, adapter: ConnectorAdapter, connector_id: str) -> None:
        """Require the adapter to satisfy the protocol and declare the requested connector."""
        try:
            adapter_descriptor: ConnectorDescriptorDAO = adapter.descriptor()
        except Exception:
            raise ConnectorConfigError("adapter_descriptor_mismatch") from None
        if adapter_descriptor.connector_id != connector_id:
            raise ConnectorConfigError("adapter_descriptor_mismatch")
