"""Assemble a real ConnectorService over disposable SQLite for Telegram connector journeys."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Optional

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.connectors.adapters.telegram_tdlib.adapter import TelegramTdlibConnectorAdapter
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.dao import (
    ConnectorBindingDAO,
    ConnectorExecutionContextDAO,
    ConnectRequestDAO,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import ConnectorAdapter
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from tests.connectors.telegram_tdlib._fake_tdlib import FakeTdlibTransport

API_HASH: str = "0123456789abcdef0123456789abcdef"


class LegacyTelegramTdlibRegistry(ConnectorRegistry):
    """Pre-retirement registry that resolves ``telegram_tdlib`` to one injected adapter instance.

    WHY: Production retires new TDLib connects (``is_hidden_legacy_connector``), but these
        legacy adapter-lifecycle journeys still need TDLib-authenticated bindings, which only
        ``connect`` can produce with native session state. Injecting this registry through
        ``ConnectorService``'s public constructor re-admits TDLib for these tests only and keeps
        every service, repository and lock behavior real. The production retirement gate is
        proven separately by ``test_telegram_tdlib_cli_tui_journey`` and ``test_registry``.
    """

    def __init__(self, *, telegram_adapter: TelegramTdlibConnectorAdapter) -> None:
        """Bind the adapter returned for every ``telegram_tdlib`` resolution."""
        super().__init__()
        self._telegram_adapter: TelegramTdlibConnectorAdapter = telegram_adapter

    def is_hidden_legacy_connector(self, *, connector_id: str) -> bool:
        """Report no retired connectors so legacy TDLib journeys can create their bindings."""
        return False

    def resolve(
        self,
        *,
        connector_id: str,
        adapter_ref: Optional[str] = None,
        config: Optional[Mapping[str, object]] = None,
    ) -> ConnectorAdapter:
        """Return the injected Telegram adapter, delegating every other connector to the real registry."""
        if connector_id == "telegram_tdlib":
            return self._telegram_adapter
        return super().resolve(connector_id=connector_id, adapter_ref=adapter_ref, config=config)


class ScriptedTelegramCallbacks:
    """Answer Telegram prompts from a script and record which fields were requested."""

    def __init__(
        self,
        *,
        phone_number: str = " +1 555-000-1234 ",
        code: str = "24680",
        password: str = "correct horse battery",
        blocked_field_name: Optional[str] = None,
    ) -> None:
        """Store scripted answers; a blocked field waits until the test cancels the operation."""
        self._answers_by_field_name: dict[str, str] = {
            "phone_number": phone_number,
            "auth_code": code,
            "two_factor_password": password,
        }
        self._blocked_field_name: Optional[str] = blocked_field_name
        self.prompted_field_names: list[str] = []
        self.prompt_labels: list[str] = []
        self.blocked_prompt_reached: asyncio.Event = asyncio.Event()

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Reject OAuth presentation, which TDLib authentication never uses."""
        raise AssertionError("TDLib authentication must not present OAuth authorization")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Return the scripted secret for a field."""
        return await self._answer_prompt(prompt_label=prompt_label, field_name=field_name)

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Return the scripted text for a field."""
        return await self._answer_prompt(prompt_label=prompt_label, field_name=field_name)

    async def wait_for_manual_response(self) -> str:
        """Reject OAuth redirect waits, which TDLib authentication never uses."""
        raise AssertionError("TDLib authentication must not wait for an OAuth redirect")

    async def _answer_prompt(self, *, prompt_label: str, field_name: str) -> str:
        """Record the prompt and answer it, or block on the scripted field until cancelled."""
        self.prompted_field_names.append(field_name)
        self.prompt_labels.append(prompt_label)
        if field_name == self._blocked_field_name:
            self.blocked_prompt_reached.set()
            await asyncio.Event().wait()
        return self._answers_by_field_name[field_name]


def build_telegram_adapter(
    *,
    connectors_dir: Path,
    transport: FakeTdlibTransport,
    close_timeout_seconds: float = 0.3,
    request_timeout_seconds: float = 2.0,
) -> TelegramTdlibConnectorAdapter:
    """Build the production adapter over the fake TDLib transport and the test connector directory."""
    return TelegramTdlibConnectorAdapter(
        transport=transport,
        sessions_root=connectors_dir / "sessions" / "telegram",
        lock_manager=ConnectorLockManager(locks_dir=connectors_dir / "locks"),
        close_timeout_seconds=close_timeout_seconds,
        request_timeout_seconds=request_timeout_seconds,
    )


def build_telegram_connector_service(
    *, connectors_dir: Path, telegram_adapter: TelegramTdlibConnectorAdapter
) -> ConnectorService:
    """Assemble ConnectorService exactly like ``ConnectorService.build`` but with the pre-retirement registry."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    return ConnectorService(
        repository=repository,
        registry=LegacyTelegramTdlibRegistry(telegram_adapter=telegram_adapter),
        lock_manager=lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
        close_timeout_seconds=2.0,
    )


def build_connect_request(
    *, requested_scopes: tuple[str, ...] = (), force_reauth: bool = False
) -> ConnectRequestDAO:
    """Build the operator's ``slo connect telegram_tdlib`` request."""
    return ConnectRequestDAO(
        connector_id="telegram_tdlib",
        requested_scopes=requested_scopes,
        force_reauth=force_reauth,
    )


async def find_execution_context(*, connectors_dir: Path, connection_id: str) -> ConnectorExecutionContextDAO:
    """Read the committed connection, binding and credential back from the real connectors.db."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    await repository.open()
    try:
        connection, credential = await repository.find_connection_and_credential_atomic(
            connection_id=connection_id
        )
        binding: Optional[ConnectorBindingDAO] = await repository.find_binding(connector_id="telegram_tdlib")
    finally:
        await repository.close()
    assert connection is not None and credential is not None and binding is not None
    return ConnectorExecutionContextDAO(connection=connection, binding=binding, credential=credential)


def read_database_rows(*, connectors_dir: Path, query: str) -> list[tuple[object, ...]]:
    """Run one read-only query against the real connectors.db."""
    database_connection: sqlite3.Connection = sqlite3.connect(
        f"file:{connectors_dir / 'connectors.db'}?mode=ro", uri=True
    )
    try:
        return list(database_connection.execute(query).fetchall())
    finally:
        database_connection.close()
