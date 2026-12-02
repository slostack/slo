"""Typed adapter and interactive authentication callback boundaries."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Optional, Protocol, runtime_checkable

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.dao import (
    ActionConfirmationPreviewDAO,
    AdapterAuthRequestDAO,
    AdapterPreparedActionDAO,
    AuthResultDAO,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    ConnectorDescriptorDAO,
    ConnectorExecutionContextDAO,
    PreparedActionDAO,
    RefreshResultDAO,
)


@runtime_checkable
class AuthCallbacksProtocol(Protocol):
    """Interactive prompts and authorization presentation supplied by CLI or TUI."""

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Present an authorization URL and safe user instructions."""
        ...

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Prompt for sensitive connector input without echoing it."""
        ...

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Prompt for ordinary connector text input."""
        ...

    async def wait_for_manual_response(self) -> str:
        """Wait interruptibly for a manually pasted authorization redirect."""
        ...


@runtime_checkable
class ConnectorAdapter(Protocol):
    """Uniform zero-argument inert adapter contract for built-in and custom connectors."""

    def descriptor(self) -> ConnectorDescriptorDAO:
        """Return the adapter's pure connector capabilities."""
        ...

    def actions(self) -> tuple[ConnectorActionSpecDAO, ...]:
        """Return the adapter's declared action specifications."""
        ...

    async def authenticate(
        self, *, request: AdapterAuthRequestDAO, callbacks: AuthCallbacksProtocol
    ) -> AuthResultDAO:
        """Authenticate and return a typed credential result."""
        ...

    async def refresh(self, *, context: ConnectorExecutionContextDAO) -> RefreshResultDAO:
        """Refresh credentials using the supplied committed context."""
        ...

    async def revoke(self, *, context: ConnectorExecutionContextDAO) -> None:
        """Revoke provider credentials where supported."""
        ...

    async def prepare_action(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Mapping[str, object],
    ) -> AdapterPreparedActionDAO:
        """Prepare a provider operation and its user-visible confirmation preview."""
        ...

    async def execute(
        self,
        *,
        context: ConnectorExecutionContextDAO,
        action_id: str,
        arguments: Optional[Mapping[str, object]] = None,
        prepared_action: Optional[PreparedActionDAO] = None,
    ) -> ConnectorActionResultDAO:
        """Execute either a read with arguments or a confirmed prepared mutation."""
        ...

    async def close(self) -> None:
        """Release adapter-owned clients and native sessions before local cleanup."""
        ...
