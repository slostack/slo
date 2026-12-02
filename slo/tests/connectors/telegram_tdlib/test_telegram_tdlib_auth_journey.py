"""Telegram TDLib authentication, session lease and teardown journeys through the real ConnectorService."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sqlite3
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Optional
from uuid import uuid4

import pytest

from src.connectors.adapters.telegram_tdlib.adapter import TelegramTdlibConnectorAdapter
from src.connectors.dao import (
    AdapterAuthRequestDAO,
    ConnectionStatusDAO,
    ConnectorActionResultDAO,
    DisconnectResultDAO,
)
from src.connectors.errors import (
    ConnectorAuthError,
    ConnectorBusyError,
    ConnectorSecurityError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
)
from src.connectors.service import ConnectorService
from tests.connectors.telegram_tdlib._fake_tdlib import FakeTdlibTransport, FakeTelegramAccount
from tests.connectors.telegram_tdlib._telegram_service import (
    API_HASH,
    ScriptedTelegramCallbacks,
    build_connect_request,
    build_telegram_adapter,
    build_telegram_connector_service,
    find_execution_context,
    read_database_rows,
)

_REPO_ROOT: Path = Path(__file__).resolve().parents[3]
_LOCK_HOLDER: Path = _REPO_ROOT / "tests" / "connectors" / "_lock_holder_process.py"


@pytest.fixture(autouse=True)
def telegram_tdlib_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide synthetic TDLib application credentials for every journey."""
    monkeypatch.setenv("SLO_TELEGRAM_TDLIB_API_ID", "999999")
    monkeypatch.setenv("SLO_TELEGRAM_TDLIB_API_HASH", API_HASH)
    monkeypatch.delenv("SLO_TELEGRAM_TDLIB_LIBRARY_PATH", raising=False)


def _sessions_root(*, connectors_dir: Path) -> Path:
    """Return the Telegram provider sessions root."""
    return connectors_dir / "sessions" / "telegram"


def _staging_dirs(*, connectors_dir: Path) -> list[Path]:
    """Return the staging directories left under the Telegram sessions root."""
    sessions_root: Path = _sessions_root(connectors_dir=connectors_dir)
    return sorted(sessions_root.glob(".staging-*")) if sessions_root.exists() else []


def _sent_requests(*, transport: FakeTdlibTransport, request_type: str) -> list[dict[str, object]]:
    """Return every recorded request of one TDLib type."""
    return [tdlib_request for tdlib_request in transport.requests if tdlib_request["@type"] == request_type]


async def test_service_connect_v180_phone_code_2fa_persists_session_key_and_redacts_derived_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Connect with phone, code and 2FA; commit the hex key; close before promotion; leak no secret."""
    caplog.set_level(logging.DEBUG)
    connectors_dir: Path = tmp_path / "connectors"
    transport: FakeTdlibTransport = FakeTdlibTransport(account=FakeTelegramAccount())
    telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
    )
    callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks()
    assert build_connect_request().adapter_reference is None

    connection_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(), callbacks=callbacks
    )

    assert connection_status.status == "connected"
    assert connection_status.account_label == "@alice (+1***1234)"
    assert connection_status.granted_scopes == ("telegram.read", "telegram.send")
    request_types: list[str] = transport.request_types()
    assert request_types[0] == "getCurrentState"
    assert "getOption" not in request_types
    assert request_types.index("getCurrentState") < request_types.index("setTdlibParameters")
    assert request_types[-1] == "close"
    tdlib_parameters: object = _sent_requests(transport=transport, request_type="setTdlibParameters")[0][
        "parameters"
    ]
    assert isinstance(tdlib_parameters, dict)
    assert (tdlib_parameters["@type"], tdlib_parameters["use_file_database"]) == ("tdlibParameters", True)
    assert callbacks.prompted_field_names == ["phone_number", "auth_code", "two_factor_password"]
    password_prompt: str = callbacks.prompt_labels[-1]
    assert "\n" not in password_prompt and "\x07" not in password_prompt
    assert "x" * 65 not in password_prompt

    ((connection_id, provider_key, auth_method, account_subject, credential_version),) = read_database_rows(
        connectors_dir=connectors_dir,
        query="SELECT connection_id, provider_key, auth_method, account_subject, credential_version "
        "FROM provider_connections",
    )
    assert (provider_key, auth_method, account_subject, credential_version) == (
        "telegram",
        "tdlib_phone",
        "424242",
        1,
    )
    ((session_key, access_token, extra_secrets_json),) = read_database_rows(
        connectors_dir=connectors_dir,
        query="SELECT session_key, access_token, extra_secrets_json FROM provider_credentials",
    )
    assert isinstance(session_key, str) and len(session_key) == 64 and session_key == session_key.lower()
    assert (access_token, json.loads(str(extra_secrets_json))) == (None, {})
    derived_key: str = base64.b64encode(bytes.fromhex(session_key)).decode("ascii")
    assert (
        _sent_requests(transport=transport, request_type="checkDatabaseEncryptionKey")[0]["encryption_key"]
        == derived_key
    )
    ((connector_id, transport_mode, config_json),) = read_database_rows(
        connectors_dir=connectors_dir,
        query="SELECT connector_id, transport_mode, config_json FROM connector_bindings",
    )
    assert (connector_id, transport_mode, json.loads(str(config_json))) == (
        "telegram_tdlib",
        "native",
        {"telegram_user_id": 424242},
    )
    assert stat.S_IMODE((connectors_dir / "connectors.db").stat().st_mode) == 0o600
    live_session_dir: Path = _sessions_root(connectors_dir=connectors_dir) / str(connection_id)
    assert (live_session_dir / "db" / "fake_td.authorized").read_text(encoding="utf-8") == "424242"
    assert stat.S_IMODE(live_session_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((live_session_dir / "db").stat().st_mode) == 0o700
    assert _staging_dirs(connectors_dir=connectors_dir) == []
    assert list(_sessions_root(connectors_dir=connectors_dir).glob("*.journal.json")) == []
    assert telegram_adapter.is_close_confirmed(connection_id=str(connection_id))
    assert telegram_adapter.active_session_lease(connection_id=str(connection_id)) is None
    observable_output: str = caplog.text + repr(connection_status) + connection_status.model_dump_json()
    for secret_value in (
        API_HASH,
        session_key,
        derived_key,
        "+15550001234",
        "24680",
        "correct horse battery",
    ):
        assert secret_value not in observable_output
    await service.close()

    echo_connectors_dir: Path = tmp_path / "echo-connectors"
    echo_account: FakeTelegramAccount = FakeTelegramAccount()
    echo_account.echo_encryption_key_in_errors = True
    echo_transport: FakeTdlibTransport = FakeTdlibTransport(account=echo_account)
    echo_service: ConnectorService = build_telegram_connector_service(
        connectors_dir=echo_connectors_dir,
        telegram_adapter=build_telegram_adapter(connectors_dir=echo_connectors_dir, transport=echo_transport),
    )
    with pytest.raises(ConnectorAuthError) as password_error:
        await echo_service.connect(
            request=build_connect_request(), callbacks=ScriptedTelegramCallbacks(password="wrong password")
        )
    assert password_error.value.error_code == "password_hash_invalid"
    echoed_derived_key: str = str(
        _sent_requests(transport=echo_transport, request_type="checkDatabaseEncryptionKey")[0][
            "encryption_key"
        ]
    )
    assert echoed_derived_key not in str(password_error.value) + caplog.text
    assert (
        read_database_rows(connectors_dir=echo_connectors_dir, query="SELECT * FROM provider_connections")
        == []
    )
    assert _staging_dirs(connectors_dir=echo_connectors_dir) == []
    await echo_service.close()


@pytest.mark.parametrize(
    ("scenario", "expected_error_code"),
    [
        ("phone_code_invalid", "phone_code_invalid"),
        ("password_hash_invalid", "password_hash_invalid"),
        ("wait_registration", "unregistered_phone_number"),
        ("wait_other_device", "unsupported_auth_state_other_device"),
        ("unknown_future_state", "unsupported_auth_state"),
        ("stalled_transition", "tdlib_auth_state_timeout"),
        ("transition_loop", "auth_loop_exceeded"),
        ("invalid_phone_number", "invalid_phone_number"),
    ],
)
async def test_exhaustive_auth_states_fail_closed_and_remove_confirmed_staging(
    tmp_path: Path, scenario: str, expected_error_code: str
) -> None:
    """Reject every unsupported or failed auth path, close TDLib, and let the service remove staging."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks()
    scenario_setups: dict[str, Callable[[], None]] = {
        "phone_code_invalid": lambda: setattr(account, "code", "13579"),
        "password_hash_invalid": lambda: setattr(account, "password", "another password"),
        "wait_registration": lambda: setattr(
            account, "state_after_phone", "authorizationStateWaitRegistration"
        ),
        "wait_other_device": lambda: setattr(
            account, "state_after_phone", "authorizationStateWaitOtherDeviceConfirmation"
        ),
        "unknown_future_state": lambda: setattr(
            account, "state_after_phone", "authorizationStateWaitEmailAddress"
        ),
        "stalled_transition": lambda: setattr(account, "state_after_phone", None),
        "transition_loop": lambda: setattr(account, "state_after_code", "authorizationStateWaitPhoneNumber"),
        "invalid_phone_number": lambda: None,
    }
    scenario_setups[scenario]()
    if scenario == "invalid_phone_number":
        callbacks = ScriptedTelegramCallbacks(phone_number="5550001234")
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport, request_timeout_seconds=0.3
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
    )

    with pytest.raises(
        ConnectorAuthError if scenario != "stalled_transition" else ConnectorTransportError
    ) as auth_error:
        await service.connect(request=build_connect_request(), callbacks=callbacks)

    assert auth_error.value.error_code == expected_error_code
    assert transport.request_types()[-1] == "close"
    assert _staging_dirs(connectors_dir=connectors_dir) == []
    assert read_database_rows(connectors_dir=connectors_dir, query="SELECT * FROM provider_connections") == []
    await service.close()


async def test_duplicate_initial_state_coalesces_without_double_parameters(tmp_path: Path) -> None:
    """A duplicated WaitTdlibParameters update sends setTdlibParameters exactly once."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount(password=None)
    account.duplicate_initial_state = True
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir,
        telegram_adapter=build_telegram_adapter(connectors_dir=connectors_dir, transport=transport),
    )
    callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks()

    await service.connect(request=build_connect_request(), callbacks=callbacks)

    assert transport.request_types().count("setTdlibParameters") == 1
    assert callbacks.prompted_field_names == ["phone_number", "auth_code"]
    await service.close()


async def test_exhaustive_auth_states_cancellation_and_unconfirmed_close_staging_protection(
    tmp_path: Path,
) -> None:
    """Cancellation closes TDLib; an unconfirmed close retains the lease and staging until a late Closed."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
    )
    confirmed_callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks(blocked_field_name="auth_code")
    confirmed_connect: asyncio.Task[ConnectionStatusDAO] = asyncio.create_task(
        service.connect(request=build_connect_request(), callbacks=confirmed_callbacks)
    )
    await asyncio.wait_for(confirmed_callbacks.blocked_prompt_reached.wait(), timeout=5.0)
    confirmed_connect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await confirmed_connect
    assert transport.request_types()[-1] == "close"
    assert len(_staging_dirs(connectors_dir=connectors_dir)) == 1

    account.withhold_closed = True
    unconfirmed_callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks(
        blocked_field_name="auth_code"
    )
    unconfirmed_connect: asyncio.Task[ConnectionStatusDAO] = asyncio.create_task(
        service.connect(request=build_connect_request(), callbacks=unconfirmed_callbacks)
    )
    await asyncio.wait_for(unconfirmed_callbacks.blocked_prompt_reached.wait(), timeout=5.0)
    unconfirmed_connect.cancel()
    await asyncio.sleep(0.05)
    unconfirmed_connect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await unconfirmed_connect
    retained_connection_ids: list[str] = [
        session_lock_path.name.removesuffix(".session.lock")
        for session_lock_path in (connectors_dir / "locks").glob("*.session.lock")
        if not telegram_adapter.is_close_confirmed(
            connection_id=session_lock_path.name.removesuffix(".session.lock")
        )
    ]
    assert len(retained_connection_ids) == 1
    assert len(_staging_dirs(connectors_dir=connectors_dir)) == 2
    with pytest.raises(ConnectorBusyError):
        await telegram_adapter.close()

    transport.release_withheld_closed()
    for _poll in range(100):
        if telegram_adapter.is_close_confirmed(connection_id=retained_connection_ids[0]):
            break
        await asyncio.sleep(0.02)
    assert telegram_adapter.is_close_confirmed(connection_id=retained_connection_ids[0])
    await telegram_adapter.close()

    account.withhold_closed = True
    account.code = "13579"
    with pytest.raises(ConnectorBusyError) as close_timeout_error:
        await service.connect(request=build_connect_request(), callbacks=ScriptedTelegramCallbacks())
    assert close_timeout_error.value.error_code == "native_close_timeout"
    assert close_timeout_error.value.native_close_confirmed is False
    assert len(_staging_dirs(connectors_dir=connectors_dir)) == 3
    assert read_database_rows(connectors_dir=connectors_dir, query="SELECT * FROM provider_connections") == []
    transport.release_withheld_closed()
    await asyncio.sleep(0.1)
    await service.close()


def _update_connection_for_reauth(*, connectors_dir: Path, session_key: Optional[str] = None) -> None:
    """Mark the connection reauth_required (optionally replacing its stored key) like a runtime failure."""
    database_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    try:
        database_connection.execute("UPDATE provider_connections SET status = 'reauth_required'")
        if session_key is not None:
            database_connection.execute("UPDATE provider_credentials SET session_key = ?", (session_key,))
        database_connection.commit()
    finally:
        database_connection.close()


def _read_credential(*, connectors_dir: Path) -> tuple[str, int]:
    """Return the committed session key and credential version."""
    ((session_key, credential_version),) = read_database_rows(
        connectors_dir=connectors_dir,
        query="SELECT k.session_key, c.credential_version FROM provider_credentials AS k "
        "JOIN provider_connections AS c ON c.connection_id = k.connection_id",
    )
    return str(session_key), int(str(credential_version))


async def test_service_reconnect_scope_upgrade_identity_mismatch_key_loss_and_revoked_copy(
    tmp_path: Path,
) -> None:
    """Reconnect copies the live session without prompts; mismatches and bad keys change nothing."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir,
        telegram_adapter=build_telegram_adapter(connectors_dir=connectors_dir, transport=transport),
    )
    first_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(requested_scopes=("telegram.read",)),
        callbacks=ScriptedTelegramCallbacks(),
    )
    connection_id: str = str(first_status.connection_id)
    live_session_dir: Path = _sessions_root(connectors_dir=connectors_dir) / connection_id
    original_session_key, _first_version = _read_credential(connectors_dir=connectors_dir)

    account.username = "alice_renamed"
    upgrade_callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks()
    upgraded_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(requested_scopes=("telegram.read", "telegram.send")),
        callbacks=upgrade_callbacks,
    )
    assert upgrade_callbacks.prompted_field_names == []
    assert upgraded_status.granted_scopes == ("telegram.read", "telegram.send")
    assert upgraded_status.account_label == "@alice_renamed (+1***1234)"
    assert _read_credential(connectors_dir=connectors_dir) == (original_session_key, 2)
    assert (live_session_dir / "db" / "fake_td.authorized").exists()
    assert _staging_dirs(connectors_dir=connectors_dir) == []
    assert list(_sessions_root(connectors_dir=connectors_dir).glob(".rollback-*")) == []

    live_marker_bytes: bytes = (live_session_dir / "db" / "fake_td.key").read_bytes()
    account.user_id = 777001
    with pytest.raises(ConnectorAuthError) as identity_error:
        await service.connect(
            request=build_connect_request(requested_scopes=("telegram.read",), force_reauth=True),
            callbacks=ScriptedTelegramCallbacks(),
        )
    assert identity_error.value.error_code == "account_identity_mismatch"
    assert _read_credential(connectors_dir=connectors_dir) == (original_session_key, 2)
    assert (live_session_dir / "db" / "fake_td.key").read_bytes() == live_marker_bytes
    assert _staging_dirs(connectors_dir=connectors_dir) == []
    account.user_id = 424242

    _update_connection_for_reauth(connectors_dir=connectors_dir, session_key="z" * 64)
    with pytest.raises(ConnectorSecurityError) as key_error:
        await service.connect(request=build_connect_request(), callbacks=ScriptedTelegramCallbacks())
    assert key_error.value.error_code == "invalid_tdlib_session_key"
    assert (live_session_dir / "db" / "fake_td.key").read_bytes() == live_marker_bytes
    assert _staging_dirs(connectors_dir=connectors_dir) == []

    _update_connection_for_reauth(connectors_dir=connectors_dir, session_key=original_session_key)
    account.remotely_revoked = True
    revoked_copy_callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks()
    await service.connect(request=build_connect_request(), callbacks=revoked_copy_callbacks)
    assert revoked_copy_callbacks.prompted_field_names == ["phone_number", "auth_code", "two_factor_password"]
    rekeyed_session_key, rekeyed_version = _read_credential(connectors_dir=connectors_dir)
    assert rekeyed_session_key != original_session_key and rekeyed_version == 3
    assert (live_session_dir / "db" / "fake_td.key").read_bytes() != live_marker_bytes
    assert _staging_dirs(connectors_dir=connectors_dir) == []
    await service.close()


async def test_service_refresh_keeps_tdlib_connection_and_versions_unchanged(tmp_path: Path) -> None:
    """WHEN a TDLib session is refreshed, THEN the same credential stays connected without network I/O."""
    connectors_dir: Path = tmp_path / "connectors"
    transport: FakeTdlibTransport = FakeTdlibTransport(account=FakeTelegramAccount())
    telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
    )
    connection_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(), callbacks=ScriptedTelegramCallbacks()
    )
    connection_id: str = str(connection_status.connection_id)
    stored_versions_before: list[tuple[object, ...]] = read_database_rows(
        connectors_dir=connectors_dir,
        query="SELECT security_version, credential_version, status FROM provider_connections",
    )
    request_count_before_refresh: int = len(transport.requests)

    refreshed_status: ConnectionStatusDAO = await service.refresh(connector_id="telegram_tdlib")

    assert refreshed_status.status == "connected"
    assert len(transport.requests) == request_count_before_refresh
    assert (
        read_database_rows(
            connectors_dir=connectors_dir,
            query="SELECT security_version, credential_version, status FROM provider_connections",
        )
        == stored_versions_before
        == [(1, 1, "connected")]
    )
    assert telegram_adapter.active_session_lease(connection_id=connection_id) is None
    await service.close()


async def test_service_cold_disconnect_and_revoke_borrow_teardown_lease_and_close_before_wipe(
    tmp_path: Path,
) -> None:
    """Cold revoke logs out under the service's lease; offline logout warns; unconfirmed close wipes nothing."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir,
        telegram_adapter=build_telegram_adapter(connectors_dir=connectors_dir, transport=transport),
    )

    connection_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(), callbacks=ScriptedTelegramCallbacks()
    )
    request_count_before_disconnect: int = len(transport.requests)
    disconnect_result: DisconnectResultDAO = await service.disconnect(connector_id="telegram_tdlib")
    assert (disconnect_result.connection_deleted, disconnect_result.remote_revoked) == (True, False)
    assert len(transport.requests) == request_count_before_disconnect
    assert not (_sessions_root(connectors_dir=connectors_dir) / str(connection_status.connection_id)).exists()

    revoked_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(), callbacks=ScriptedTelegramCallbacks()
    )
    clients_before_revoke: int = len(transport.created_client_ids)
    revoke_result: DisconnectResultDAO = await service.disconnect(
        connector_id="telegram_tdlib", revoke_remote=True
    )
    assert (revoke_result.connection_deleted, revoke_result.remote_revoked) == (True, True)
    assert revoke_result.local_cleanup_completed
    assert len(transport.created_client_ids) == clients_before_revoke + 1
    assert transport.request_types(client_id=transport.created_client_ids[-1])[-1] == "logOut"
    assert not (_sessions_root(connectors_dir=connectors_dir) / str(revoked_status.connection_id)).exists()
    assert read_database_rows(connectors_dir=connectors_dir, query="SELECT * FROM provider_connections") == []

    account.remotely_revoked = False
    await service.connect(request=build_connect_request(), callbacks=ScriptedTelegramCallbacks())
    account.logout_fails = True
    offline_result: DisconnectResultDAO = await service.disconnect(
        connector_id="telegram_tdlib", revoke_remote=True
    )
    assert (offline_result.remote_revoked, offline_result.connection_deleted) == (False, True)
    assert offline_result.warnings == ("tdlib_remote_logout_failed",)
    assert transport.request_types(client_id=transport.created_client_ids[-1])[-2:] == ["logOut", "close"]

    account.logout_fails = False
    retained_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(), callbacks=ScriptedTelegramCallbacks()
    )
    account.withhold_closed = True
    retained_result: DisconnectResultDAO = await service.disconnect(
        connector_id="telegram_tdlib", revoke_remote=True
    )
    assert retained_result.local_cleanup_completed is False
    assert retained_result.connection_deleted is False
    assert (
        _sessions_root(connectors_dir=connectors_dir) / str(retained_status.connection_id) / "db"
    ).is_dir()
    assert (
        len(read_database_rows(connectors_dir=connectors_dir, query="SELECT * FROM provider_connections"))
        == 1
    )
    transport.release_withheld_closed()
    await asyncio.sleep(0.1)
    await service.close()


@pytest.mark.parametrize("revoke_remote", [False, True])
async def test_service_warm_disconnect_and_revoke_borrow_adapter_session_lease(
    tmp_path: Path, revoke_remote: bool
) -> None:
    """WHEN a service tears down its warm Telegram session, THEN it closes and removes it without self-deadlock."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
    )
    connection_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(), callbacks=ScriptedTelegramCallbacks()
    )
    connection_id: str = str(connection_status.connection_id)

    from src.connectors.service import ConnectorActionRequestDAO

    async with asyncio.timeout(5.0):
        await service.execute_action(
            request=ConnectorActionRequestDAO(
                connector_id="telegram_tdlib",
                action_id="telegram_list_chats",
                tool_call_id="telegram-warm-list",
                arguments={"limit": 1},
            )
        )
    warm_session_lease = telegram_adapter.active_session_lease(connection_id=connection_id)
    assert warm_session_lease is not None

    async with asyncio.timeout(5.0):
        disconnect_result: DisconnectResultDAO = await service.disconnect(
            connector_id="telegram_tdlib", revoke_remote=revoke_remote
        )

    assert disconnect_result.local_cleanup_completed is True
    assert disconnect_result.connection_deleted is True
    assert disconnect_result.remote_revoked is revoke_remote
    assert transport.request_types(client_id=transport.created_client_ids[-1])[-1] == (
        "logOut" if revoke_remote else "close"
    )
    assert not (_sessions_root(connectors_dir=connectors_dir) / connection_id).exists()
    assert read_database_rows(connectors_dir=connectors_dir, query="SELECT * FROM provider_connections") == []
    assert telegram_adapter.active_session_lease(connection_id=connection_id) is None
    await service.close()


async def test_service_warm_disconnect_timeout_retains_session_and_database_rows(tmp_path: Path) -> None:
    """WHEN warm TDLib withholds Closed during disconnect, THEN local state and its lease remain intact."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport, close_timeout_seconds=0.2
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
    )
    connection_status: ConnectionStatusDAO = await service.connect(
        request=build_connect_request(), callbacks=ScriptedTelegramCallbacks()
    )
    connection_id: str = str(connection_status.connection_id)
    from src.connectors.service import ConnectorActionRequestDAO

    await service.execute_action(
        request=ConnectorActionRequestDAO(
            connector_id="telegram_tdlib",
            action_id="telegram_list_chats",
            tool_call_id="telegram-warm-timeout-list",
            arguments={"limit": 1},
        )
    )
    active_session_lease = telegram_adapter.active_session_lease(connection_id=connection_id)
    assert active_session_lease is not None
    account.withhold_closed = True

    async with asyncio.timeout(5.0):
        disconnect_result: DisconnectResultDAO = await service.disconnect(connector_id="telegram_tdlib")

    assert disconnect_result.local_cleanup_completed is False
    assert disconnect_result.connection_deleted is False
    assert not telegram_adapter.is_close_confirmed(connection_id=connection_id)
    assert (_sessions_root(connectors_dir=connectors_dir) / connection_id / "db").is_dir()
    assert (
        len(read_database_rows(connectors_dir=connectors_dir, query="SELECT * FROM provider_connections"))
        == 1
    )
    assert transport.request_types(client_id=transport.created_client_ids[-1])[-1] == "close"
    competing_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir,
        transport=FakeTdlibTransport(account=account),
    )
    async with asyncio.timeout(5.0):
        with pytest.raises(ConnectorBusyError):
            await _read_chats(
                telegram_adapter=competing_adapter,
                connectors_dir=connectors_dir,
                connection_id=connection_id,
            )
    transport.release_withheld_closed()
    await asyncio.sleep(0.1)
    await service.close()


async def test_competing_service_disconnect_fails_fast_while_telegram_session_is_warm(
    tmp_path: Path,
) -> None:
    """WHEN a second service has no lease token, THEN it fails fast without wiping the owner's session."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    owner_transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    owner_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=owner_transport
    )
    owner_service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=owner_adapter
    )
    connection_status: ConnectionStatusDAO = await owner_service.connect(
        request=build_connect_request(), callbacks=ScriptedTelegramCallbacks()
    )
    connection_id: str = str(connection_status.connection_id)
    from src.connectors.service import ConnectorActionRequestDAO

    await owner_service.execute_action(
        request=ConnectorActionRequestDAO(
            connector_id="telegram_tdlib",
            action_id="telegram_list_chats",
            tool_call_id="telegram-owner-warm-list",
            arguments={"limit": 1},
        )
    )
    competing_transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    competing_service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir,
        telegram_adapter=build_telegram_adapter(connectors_dir=connectors_dir, transport=competing_transport),
    )

    async with asyncio.timeout(5.0):
        with pytest.raises(ConnectorBusyError) as busy_error:
            await competing_service.disconnect(connector_id="telegram_tdlib")

    assert busy_error.value.error_code == "session_lease_busy"
    assert competing_transport.created_client_ids == []
    assert (_sessions_root(connectors_dir=connectors_dir) / connection_id / "db").is_dir()
    assert (
        len(read_database_rows(connectors_dir=connectors_dir, query="SELECT * FROM provider_connections"))
        == 1
    )
    await owner_service.close()
    await competing_service.close()


async def _read_chats(
    *, telegram_adapter: TelegramTdlibConnectorAdapter, connectors_dir: Path, connection_id: str
) -> ConnectorActionResultDAO:
    """Run a READ+ALLOW list on the committed context read back from connectors.db."""
    return await telegram_adapter.execute(
        context=await find_execution_context(connectors_dir=connectors_dir, connection_id=connection_id),
        action_id="telegram_list_chats",
        arguments={"limit": 1},
    )


async def test_cross_process_and_same_process_lease_exclusion_and_admission_race(tmp_path: Path) -> None:
    """Competing owners fail fast without a second native open; stale admissions never open TDLib."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    warm_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=warm_adapter
    )
    connection_id: str = str(
        (
            await service.connect(request=build_connect_request(), callbacks=ScriptedTelegramCallbacks())
        ).connection_id
    )
    await _read_chats(
        telegram_adapter=warm_adapter, connectors_dir=connectors_dir, connection_id=connection_id
    )

    competing_transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    competing_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=competing_transport
    )
    with pytest.raises(ConnectorBusyError) as same_process_error:
        await _read_chats(
            telegram_adapter=competing_adapter, connectors_dir=connectors_dir, connection_id=connection_id
        )
    assert same_process_error.value.error_code == "session_lease_busy"
    assert competing_transport.created_client_ids == []
    await warm_adapter.close()
    await _read_chats(
        telegram_adapter=competing_adapter, connectors_dir=connectors_dir, connection_id=connection_id
    )
    assert len(competing_transport.created_client_ids) == 1
    await competing_adapter.close()

    lock_holder: asyncio.subprocess.Process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(_LOCK_HOLDER),
        "--mode",
        "lock",
        "--locks-dir",
        str(connectors_dir / "locks"),
        "--lock-name",
        f"{connection_id}.session.lock",
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_REPO_ROOT)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert lock_holder.stdout is not None and lock_holder.stdin is not None
        assert (await asyncio.wait_for(lock_holder.stdout.readline(), timeout=30.0)).strip() == b"locked"
        clients_before_cross_process: int = len(transport.created_client_ids)
        with pytest.raises(ConnectorBusyError):
            await _read_chats(
                telegram_adapter=warm_adapter, connectors_dir=connectors_dir, connection_id=connection_id
            )
        assert len(transport.created_client_ids) == clients_before_cross_process
        lock_holder.stdin.write(b"release\n")
        await lock_holder.stdin.drain()
        assert await asyncio.wait_for(lock_holder.wait(), timeout=30.0) == 0
    finally:
        if lock_holder.returncode is None:
            lock_holder.kill()
            await lock_holder.wait()
    await _read_chats(
        telegram_adapter=warm_adapter, connectors_dir=connectors_dir, connection_id=connection_id
    )
    await warm_adapter.close()

    stale_context = await find_execution_context(connectors_dir=connectors_dir, connection_id=connection_id)
    await service.disconnect(connector_id="telegram_tdlib")
    clients_before_stale: int = len(transport.created_client_ids)
    with pytest.raises(ConnectorStaleAuthorizationError) as deleted_error:
        await warm_adapter.execute(
            context=stale_context, action_id="telegram_list_chats", arguments={"limit": 1}
        )
    assert deleted_error.value.error_code == "connection_changed_before_session_open"
    assert not (_sessions_root(connectors_dir=connectors_dir) / connection_id).exists()

    superseded_connection_id: str = str(
        (
            await service.connect(request=build_connect_request(), callbacks=ScriptedTelegramCallbacks())
        ).connection_id
    )
    superseded_context = await find_execution_context(
        connectors_dir=connectors_dir, connection_id=superseded_connection_id
    )
    database_connection: sqlite3.Connection = sqlite3.connect(connectors_dir / "connectors.db")
    database_connection.execute("UPDATE provider_connections SET credential_version = 2")
    database_connection.execute("UPDATE provider_credentials SET credential_version = 2")
    database_connection.commit()
    database_connection.close()
    clients_before_superseded: int = len(transport.created_client_ids)
    with pytest.raises(ConnectorStaleAuthorizationError):
        await warm_adapter.execute(
            context=superseded_context, action_id="telegram_list_chats", arguments={"limit": 1}
        )
    assert len(transport.created_client_ids) == clients_before_superseded
    assert clients_before_superseded > clients_before_stale
    await service.close()


async def test_borrowed_lease_disconnect_revoke_reconnect_and_close_timeout(tmp_path: Path) -> None:
    """Warm revoke and reconnect compose with the warm lease; an unconfirmed close retains the lease."""
    connectors_dir: Path = tmp_path / "connectors"
    account: FakeTelegramAccount = FakeTelegramAccount()
    transport: FakeTdlibTransport = FakeTdlibTransport(account=account)
    telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
    )
    connection_id: str = str(
        (
            await service.connect(
                request=build_connect_request(requested_scopes=("telegram.read",)),
                callbacks=ScriptedTelegramCallbacks(),
            )
        ).connection_id
    )

    await _read_chats(
        telegram_adapter=telegram_adapter, connectors_dir=connectors_dir, connection_id=connection_id
    )
    warm_client_id: int = transport.created_client_ids[-1]
    reconnect_callbacks: ScriptedTelegramCallbacks = ScriptedTelegramCallbacks()
    await service.connect(
        request=build_connect_request(requested_scopes=("telegram.read", "telegram.send")),
        callbacks=reconnect_callbacks,
    )
    assert transport.request_types(client_id=warm_client_id)[-1] == "close"
    assert reconnect_callbacks.prompted_field_names == []
    assert telegram_adapter.active_session_lease(connection_id=connection_id) is None

    await _read_chats(
        telegram_adapter=telegram_adapter, connectors_dir=connectors_dir, connection_id=connection_id
    )
    warm_client_id = transport.created_client_ids[-1]
    warm_lease = telegram_adapter.active_session_lease(connection_id=connection_id)
    assert warm_lease is not None and warm_lease.connection_id == connection_id
    warm_context = (
        await find_execution_context(connectors_dir=connectors_dir, connection_id=connection_id)
    ).model_copy(update={"borrowed_session_lease": warm_lease})
    await telegram_adapter.revoke(context=warm_context)
    assert transport.created_client_ids[-1] == warm_client_id
    assert transport.request_types(client_id=warm_client_id)[-1] == "logOut"
    assert telegram_adapter.active_session_lease(connection_id=connection_id) is None

    # Simulate a fresh remote sign-in so the same live session can become warm again.
    account.remotely_revoked = False
    (_sessions_root(connectors_dir=connectors_dir) / connection_id / "db" / "fake_td.authorized").write_text(
        "424242", encoding="utf-8"
    )
    await _read_chats(
        telegram_adapter=telegram_adapter, connectors_dir=connectors_dir, connection_id=connection_id
    )
    account.withhold_closed = True
    close_task: asyncio.Task[None] = asyncio.create_task(telegram_adapter.close())
    await asyncio.sleep(0.05)
    close_task.cancel()
    await asyncio.sleep(0.05)
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task
    assert not telegram_adapter.is_close_confirmed(connection_id=connection_id)
    competing_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=FakeTdlibTransport(account=account)
    )
    with pytest.raises(ConnectorBusyError):
        await _read_chats(
            telegram_adapter=competing_adapter, connectors_dir=connectors_dir, connection_id=connection_id
        )
    with pytest.raises(ConnectorBusyError) as retained_error:
        await telegram_adapter.close()
    assert (retained_error.value.error_code, retained_error.value.native_close_confirmed) == (
        "native_close_timeout",
        False,
    )

    transport.release_withheld_closed()
    for _poll in range(100):
        if telegram_adapter.is_close_confirmed(connection_id=connection_id):
            break
        await asyncio.sleep(0.02)
    await telegram_adapter.close()
    account.withhold_closed = False
    await _read_chats(
        telegram_adapter=competing_adapter, connectors_dir=connectors_dir, connection_id=connection_id
    )
    await competing_adapter.close()
    await service.close()


async def test_session_dir_symlink_and_permission_guards_fail_closed_before_native_open(
    tmp_path: Path,
) -> None:
    """A symlinked staging dir or a group-accessible live dir is rejected before any TDLib client exists."""
    connectors_dir: Path = tmp_path / "connectors"
    transport: FakeTdlibTransport = FakeTdlibTransport(account=FakeTelegramAccount())
    telegram_adapter: TelegramTdlibConnectorAdapter = build_telegram_adapter(
        connectors_dir=connectors_dir, transport=transport
    )
    service: ConnectorService = build_telegram_connector_service(
        connectors_dir=connectors_dir, telegram_adapter=telegram_adapter
    )
    connection_id: str = str(
        (
            await service.connect(request=build_connect_request(), callbacks=ScriptedTelegramCallbacks())
        ).connection_id
    )
    clients_after_connect: int = len(transport.created_client_ids)

    outside_dir: Path = tmp_path / "outside"
    outside_dir.mkdir(mode=0o700)
    symlinked_staging_name: str = f".staging-{uuid4()}"
    (_sessions_root(connectors_dir=connectors_dir) / symlinked_staging_name).symlink_to(outside_dir)
    with pytest.raises(ConnectorSecurityError) as symlink_error:
        await telegram_adapter.authenticate(
            request=AdapterAuthRequestDAO(
                connector_id="telegram_tdlib",
                provider_key="telegram",
                target_connection_id=str(uuid4()),
                staging_session_dir=symlinked_staging_name,
            ),
            callbacks=ScriptedTelegramCallbacks(),
        )
    assert symlink_error.value.error_code == "session_path_outside_root"
    assert list(outside_dir.iterdir()) == []

    live_session_dir: Path = _sessions_root(connectors_dir=connectors_dir) / connection_id
    live_session_dir.chmod(0o750)
    with pytest.raises(ConnectorSecurityError) as permission_error:
        await _read_chats(
            telegram_adapter=telegram_adapter, connectors_dir=connectors_dir, connection_id=connection_id
        )
    assert permission_error.value.error_code == "insecure_session_dir_permissions"
    assert len(transport.created_client_ids) == clients_after_connect
    live_session_dir.chmod(0o700)
    await service.close()
