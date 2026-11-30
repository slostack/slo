"""Synthetic Telegram Bot API HTTP provider and real connector service assembly."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Optional

import httpx

from src.connectors.adapters.telegram_bot.adapter import TelegramBotConnectorAdapter
from src.connectors.adapters.telegram_bot.client import TelegramBotAPIClient
from src.connectors.registry import ConnectorRegistry
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.connectors.auth.refresher import ConnectorTokenRefresher
from src.connectors.locks import ConnectorLockManager
from src.connectors.dao import ConnectorBindingDAO, ConnectorExecutionContextDAO

SYNTHETIC_BOT_TOKEN: str = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


class SyntheticTelegramBotAPI:
    """Model only getMe, getChat and sendMessage responses without network access."""

    def __init__(self, *, bot_id: int, username: str = "example_slo_bot") -> None:
        """Set safe identity facts and initialize request outcome controls."""
        self.bot_id: int = bot_id
        self.username: str = username
        self.methods: list[str] = []
        self.payloads: list[dict[str, object]] = []
        self.seen_tokens: list[str] = []
        self.next_get_me_is_bot: bool = True
        self.next_get_me_status: Optional[int] = None
        self.next_send_status: Optional[int] = None
        self.next_send_timeout_after_accept: bool = False
        self._next_message_id: int = 10

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Return strict Bot API JSON or a controlled third-party transport failure."""
        path_parts: list[str] = request.url.path.split("/")
        method_name: str = path_parts[-1]
        bot_token: str = path_parts[-2].removeprefix("bot")
        self.methods.append(method_name)
        self.seen_tokens.append(bot_token)
        request_payload: object = json.loads(request.content.decode("utf-8")) if request.content else {}
        if not isinstance(request_payload, dict):
            return httpx.Response(status_code=400, json={"ok": False, "error_code": 400})
        self.payloads.append(request_payload)
        if method_name == "getMe":
            if self.next_get_me_status is not None:
                status_code: int = self.next_get_me_status
                self.next_get_me_status = None
                return httpx.Response(status_code=status_code, json={"ok": False, "error_code": status_code})
            return httpx.Response(
                status_code=200,
                json={
                    "ok": True,
                    "result": {
                        "id": self.bot_id,
                        "is_bot": self.next_get_me_is_bot,
                        "first_name": "Synthetic Bot",
                        "username": self.username or None,
                    },
                },
            )
        if method_name == "getChat":
            if request_payload.get("chat_id") != "@unknown_bot_chat":
                return httpx.Response(
                    status_code=200,
                    json={
                        "ok": True,
                        "result": {
                            "id": -1001234,
                            "type": "supergroup",
                            "title": "Synthetic group",
                            "username": "known_group",
                        },
                    },
                )
            return httpx.Response(status_code=400, json={"ok": False, "error_code": 400})
        if method_name == "sendMessage":
            if self.next_send_status is not None:
                status_code = self.next_send_status
                self.next_send_status = None
                return httpx.Response(
                    status_code=status_code,
                    json={"ok": False, "error_code": status_code},
                )
            accepted_message: dict[str, object] = {
                "message_id": self._next_message_id,
                "date": 1_800_000_000,
                "chat": {"id": request_payload.get("chat_id", 123), "type": "private"},
                "text": request_payload.get("text"),
            }
            self._next_message_id += 1
            if self.next_send_timeout_after_accept:
                self.next_send_timeout_after_accept = False
                raise httpx.ReadTimeout("provider timed out after acceptance", request=request)
            return httpx.Response(status_code=200, json={"ok": True, "result": accepted_message})
        return httpx.Response(status_code=404, json={"ok": False, "error_code": 404})


def build_synthetic_bot_http_transport(*, synthetic_bot_api: SyntheticTelegramBotAPI) -> httpx.MockTransport:
    """Build the one third-party HTTP seam used by every Bot API test."""
    return httpx.MockTransport(handler=synthetic_bot_api.handle_request)


def build_bot_connector_service(
    *,
    connectors_dir: Path,
    registry: ConnectorRegistry,
    telegram_adapter: Optional[TelegramBotConnectorAdapter] = None,
    http_transport: Optional[httpx.AsyncBaseTransport] = None,
) -> ConnectorService:
    """Assemble ConnectorService with real SQLite/locks and the test-owned Bot HTTP adapter."""
    resolved_registry: ConnectorRegistry = registry
    if telegram_adapter is not None:
        resolved_registry = ConnectorRegistry(telegram_bot_adapter_factory=lambda: telegram_adapter)
    elif http_transport is not None:
        resolved_registry = ConnectorRegistry(
            telegram_bot_adapter_factory=lambda: TelegramBotConnectorAdapter(
                client_factory=lambda token: TelegramBotAPIClient(token=token, transport=http_transport)
            )
        )
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=connectors_dir / "locks")
    return ConnectorService(
        repository=repository,
        registry=resolved_registry,
        lock_manager=lock_manager,
        refresher=ConnectorTokenRefresher(repository=repository, lock_manager=lock_manager),
    )


def build_connect_request():
    """Return the fixed built-in Bot API connection request."""
    from src.connectors.dao import ConnectRequestDAO

    return ConnectRequestDAO(connector_id="telegram_bot")


async def find_bot_execution_context(*, connectors_dir: Path) -> ConnectorExecutionContextDAO:
    """Read the bot connection, isolated binding and token back from real connector SQLite."""
    repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
    await repository.open()
    try:
        binding: Optional[ConnectorBindingDAO] = await repository.find_binding(connector_id="telegram_bot")
        if binding is None:
            raise AssertionError("Telegram Bot binding was not persisted")
        connection, credential = await repository.find_connection_and_credential_atomic(
            connection_id=binding.connection_id
        )
    finally:
        await repository.close()
    if connection is None or credential is None:
        raise AssertionError("Telegram Bot connection or credential was not persisted")
    return ConnectorExecutionContextDAO(connection=connection, binding=binding, credential=credential)


def read_bot_audit_rows(*, connectors_dir: Path) -> list[sqlite3.Row]:
    """Read persisted Bot API audit outcomes and safe summaries from SQLite."""
    database_connection: sqlite3.Connection = sqlite3.connect(
        f"file:{connectors_dir / 'connectors.db'}?mode=ro", uri=True
    )
    database_connection.row_factory = sqlite3.Row
    try:
        return list(
            database_connection.execute(
                "SELECT action_id, outcome, summary_redacted FROM action_audit_log ORDER BY created_at, rowid"
            )
        )
    finally:
        database_connection.close()
