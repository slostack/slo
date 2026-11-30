"""Configuration, key codec, native loader and process-global receiver behavior for TDLib."""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pydantic
import pytest

from src.connectors.adapters.telegram_tdlib.client import TdlibSessionClient
from src.connectors.adapters.telegram_tdlib.config import TdlibSessionKeyCodec, TelegramTdlibConfigDAO
from src.connectors.adapters.telegram_tdlib.dao import (
    TelegramReplyMessageArgsDAO,
    TelegramSearchMessagesArgsDAO,
    TelegramSendMessageArgsDAO,
)
from src.connectors.adapters.telegram_tdlib.transport import TdlibGlobalReceiver, TdlibNativeRuntimeRegistry
from src.connectors.errors import ConnectorConfigError, ConnectorSecurityError, ConnectorTransportError
from src.connectors.locks import ConnectorLockManager
from tests.connectors.telegram_tdlib._fake_tdlib import FakeTdlibTransport, FakeTelegramAccount

_API_HASH: str = "0123456789abcdef0123456789abcdef"
_SESSION_KEY: str = "ab" * 32
_REPOSITORY_ROOT: Path = Path(__file__).resolve().parents[3]


def test_suite_isolation_clears_inherited_credentials_but_keeps_operator_library_path(tmp_path: Path) -> None:
    """Drop inherited canonical and alias credentials while the opt-in native library path survives."""
    scratch_dir: Path = tmp_path / "scratch"
    scratch_dir.mkdir()
    library_path: str = str(tmp_path / "libtdjson.so")
    script: str = (
        "import os, shutil, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from tests.state_isolation import isolate_suite_slo_home\n"
        "shutil.rmtree(isolate_suite_slo_home())\n"
        "print(sorted(name for name in os.environ if name.startswith('SLO_TELEGRAM')))\n"
    )
    result: subprocess.CompletedProcess[str] = subprocess.run(
        args=[sys.executable, "-I", "-B", "-c", script, str(_REPOSITORY_ROOT)],
        cwd=tmp_path,
        env={
            "PATH": os.defpath,
            "TMPDIR": str(scratch_dir),
            "HOME": str(tmp_path / "home"),
            "SLO_HOME": str(tmp_path / "slo"),
            "SLO_TELEGRAM_TDLIB_API_ID": "999999",
            "SLO_TELEGRAM_TDLIB_API_HASH": _API_HASH,
            "SLO_TELEGRAM_APP_ID": "999999",
            "SLO_TELEGRAM_API_HASH": _API_HASH,
            "SLO_TELEGRAM_TDLIB_LIBRARY_PATH": library_path,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['SLO_TELEGRAM_TDLIB_LIBRARY_PATH']"


def _clear_telegram_config_env(*, monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove canonical, alias and library keys so inherited operator env cannot select values."""
    for environment_key in (
        "SLO_TELEGRAM_TDLIB_API_ID",
        "SLO_TELEGRAM_TDLIB_API_HASH",
        "SLO_TELEGRAM_APP_ID",
        "SLO_TELEGRAM_API_HASH",
        "SLO_TELEGRAM_TDLIB_LIBRARY_PATH",
    ):
        monkeypatch.delenv(name=environment_key, raising=False)


def test_config_uses_operator_environment_aliases_when_canonical_keys_are_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Load synthetic Telegram credentials from the operator's exported env names."""
    _clear_telegram_config_env(monkeypatch=monkeypatch)
    monkeypatch.setenv(name="SLO_TELEGRAM_APP_ID", value="999999")
    monkeypatch.setenv(name="SLO_TELEGRAM_API_HASH", value=_API_HASH)

    config: TelegramTdlibConfigDAO = TelegramTdlibConfigDAO.from_env()

    assert (config.api_id, config.api_hash) == (999999, _API_HASH)


def test_config_prefers_canonical_keys_and_allows_per_setting_alias_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prefer canonical values while independently filling missing credential settings."""
    _clear_telegram_config_env(monkeypatch=monkeypatch)
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="123456")
    monkeypatch.setenv(name="SLO_TELEGRAM_APP_ID", value="999999")
    monkeypatch.setenv(name="SLO_TELEGRAM_API_HASH", value=_API_HASH)

    config: TelegramTdlibConfigDAO = TelegramTdlibConfigDAO.from_env()

    assert (config.api_id, config.api_hash) == (123456, _API_HASH)

    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_HASH", value="abcdef0123456789abcdef0123456789")
    monkeypatch.setenv(name="SLO_TELEGRAM_API_HASH", value=_API_HASH)
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="")

    config = TelegramTdlibConfigDAO.from_env()

    assert (config.api_id, config.api_hash) == (999999, "abcdef0123456789abcdef0123456789")

    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="123456")
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_HASH", value="")

    config = TelegramTdlibConfigDAO.from_env()

    assert (config.api_id, config.api_hash) == (123456, _API_HASH)

    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="")
    monkeypatch.setenv(name="SLO_TELEGRAM_APP_ID", value="")

    with pytest.raises(ConnectorConfigError) as missing_api_id_error:
        TelegramTdlibConfigDAO.from_env()

    assert missing_api_id_error.value.error_code == "missing_SLO_TELEGRAM_TDLIB_API_ID"

    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="123456")
    monkeypatch.setenv(name="SLO_TELEGRAM_API_HASH", value="")

    with pytest.raises(ConnectorConfigError) as missing_api_hash_error:
        TelegramTdlibConfigDAO.from_env()

    assert missing_api_hash_error.value.error_code == "missing_SLO_TELEGRAM_TDLIB_API_HASH"


def test_config_invalid_operator_alias_reports_only_the_alias_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Name only the invalid fallback key and never include its supplied value."""
    _clear_telegram_config_env(monkeypatch=monkeypatch)
    invalid_api_id: str = "999999-secret"
    monkeypatch.setenv(name="SLO_TELEGRAM_APP_ID", value=invalid_api_id)
    monkeypatch.setenv(name="SLO_TELEGRAM_API_HASH", value=_API_HASH)

    with pytest.raises(ConnectorConfigError) as api_id_error:
        TelegramTdlibConfigDAO.from_env()

    assert api_id_error.value.error_code == "invalid_SLO_TELEGRAM_APP_ID"
    assert invalid_api_id not in str(api_id_error.value)

    monkeypatch.setenv(name="SLO_TELEGRAM_APP_ID", value="2147483648")

    with pytest.raises(ConnectorConfigError) as api_id_overflow_error:
        TelegramTdlibConfigDAO.from_env()

    assert api_id_overflow_error.value.error_code == "invalid_SLO_TELEGRAM_APP_ID"

    monkeypatch.setenv(name="SLO_TELEGRAM_APP_ID", value="999999")
    invalid_api_hash: str = "not-a-hash-but-never-echo-this"
    monkeypatch.setenv(name="SLO_TELEGRAM_API_HASH", value=invalid_api_hash)

    with pytest.raises(ConnectorConfigError) as api_hash_error:
        TelegramTdlibConfigDAO.from_env()

    assert api_hash_error.value.error_code == "invalid_SLO_TELEGRAM_API_HASH"
    assert invalid_api_hash not in str(api_hash_error.value)


def test_config_invalid_canonical_values_fail_without_using_valid_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject invalid nonempty canonical values even when matching aliases are valid."""
    _clear_telegram_config_env(monkeypatch=monkeypatch)
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="0")
    monkeypatch.setenv(name="SLO_TELEGRAM_APP_ID", value="999999")
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_HASH", value="invalid-canonical-hash")
    monkeypatch.setenv(name="SLO_TELEGRAM_API_HASH", value=_API_HASH)

    with pytest.raises(ConnectorConfigError) as api_id_error:
        TelegramTdlibConfigDAO.from_env()
    assert api_id_error.value.error_code == "invalid_SLO_TELEGRAM_TDLIB_API_ID"

    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="999999")
    with pytest.raises(ConnectorConfigError) as api_hash_error:
        TelegramTdlibConfigDAO.from_env()
    assert api_hash_error.value.error_code == "invalid_SLO_TELEGRAM_TDLIB_API_HASH"


def test_config_key_codec_loader_pinned_version_and_path_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject invalid TDLib config, session keys and library paths without echoing secret values."""
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="999999")
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_HASH", value=_API_HASH)
    monkeypatch.delenv(name="SLO_TELEGRAM_APP_ID", raising=False)
    monkeypatch.delenv(name="SLO_TELEGRAM_API_HASH", raising=False)
    monkeypatch.delenv(name="SLO_TELEGRAM_TDLIB_LIBRARY_PATH", raising=False)
    config: TelegramTdlibConfigDAO = TelegramTdlibConfigDAO.from_env()
    assert (config.api_id, config.api_hash, config.library_path) == (999999, _API_HASH, None)

    for invalid_api_id in ("true", "0", "2147483648", "12x"):
        monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value=invalid_api_id)
        with pytest.raises(ConnectorConfigError) as api_id_error:
            TelegramTdlibConfigDAO.from_env()
        assert api_id_error.value.error_code == "invalid_SLO_TELEGRAM_TDLIB_API_ID"
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="999999")
    monkeypatch.delenv(name="SLO_TELEGRAM_TDLIB_API_ID")
    with pytest.raises(ConnectorConfigError) as missing_error:
        TelegramTdlibConfigDAO.from_env()
    assert missing_error.value.error_code == "missing_SLO_TELEGRAM_TDLIB_API_ID"
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_ID", value="999999")
    monkeypatch.delenv(name="SLO_TELEGRAM_TDLIB_API_HASH")
    with pytest.raises(ConnectorConfigError) as missing_api_hash_error:
        TelegramTdlibConfigDAO.from_env()
    assert missing_api_hash_error.value.error_code == "missing_SLO_TELEGRAM_TDLIB_API_HASH"
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_HASH", value=_API_HASH)

    invalid_api_hash: str = "not-a-hash-but-very-secret-value"
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_HASH", value=invalid_api_hash)
    with pytest.raises(ConnectorConfigError) as api_hash_error:
        TelegramTdlibConfigDAO.from_env()
    assert api_hash_error.value.error_code == "invalid_SLO_TELEGRAM_TDLIB_API_HASH"
    assert invalid_api_hash not in str(api_hash_error.value)
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_API_HASH", value=_API_HASH)

    missing_library: Path = tmp_path / "missing" / "libtdjson.so"
    monkeypatch.setenv(name="SLO_TELEGRAM_TDLIB_LIBRARY_PATH", value=str(missing_library))
    with pytest.raises(ConnectorConfigError) as library_error:
        TelegramTdlibConfigDAO.from_env()
    assert library_error.value.error_code == "invalid_SLO_TELEGRAM_TDLIB_LIBRARY_PATH"
    with pytest.raises(ConnectorConfigError) as loader_error:
        TdlibNativeRuntimeRegistry.acquire(library_path=missing_library)
    assert loader_error.value.error_code == "tdlib_library_not_found"
    not_a_library: Path = tmp_path / "libtdjson.so"
    not_a_library.write_bytes(b"not an ELF shared object")
    with pytest.raises(ConnectorConfigError) as load_error:
        TdlibNativeRuntimeRegistry.acquire(library_path=not_a_library)
    assert load_error.value.error_code == "tdlib_library_load_failed"

    assert TdlibSessionKeyCodec.validate_session_key_hex(session_key=_SESSION_KEY) == _SESSION_KEY
    derived_key: str = TdlibSessionKeyCodec.encode_tdlib_db_key_base64(session_key=_SESSION_KEY)
    assert len(derived_key) == 44
    assert base64.b64decode(derived_key) == bytes.fromhex(_SESSION_KEY)
    for invalid_session_key in ("ab" * 31, "AB" * 32, "zz" * 32, "", "ab" * 33):
        with pytest.raises(ConnectorSecurityError) as key_error:
            TdlibSessionKeyCodec.encode_tdlib_db_key_base64(session_key=invalid_session_key)
        assert key_error.value.error_code == "invalid_tdlib_session_key"
        assert not invalid_session_key or invalid_session_key not in str(key_error.value)


def test_action_argument_daos_enforce_tdlib_wire_bounds_and_cursor_modes() -> None:
    """Reject bool-as-int, int53 overflow, blank text and cursors irrelevant to the search mode."""
    TelegramSendMessageArgsDAO(chat_id=-(2**53 - 1), text="hello")
    for invalid_send_arguments in (
        {"chat_id": True, "text": "hello"},
        {"chat_id": 2**53, "text": "hello"},
        {"chat_id": 1, "text": "   "},
        {"chat_id": 1, "text": "x" * 4097},
        {"chat_id": 1, "text": "hi", "disable_notification": 1},
        {"chat_id": 1, "text": "hi", "unexpected": "field"},
    ):
        with pytest.raises(pydantic.ValidationError):
            TelegramSendMessageArgsDAO.model_validate(invalid_send_arguments)
    with pytest.raises(pydantic.ValidationError):
        TelegramReplyMessageArgsDAO(chat_id=1, reply_to_message_id=0, text="hi")
    assert (
        TelegramReplyMessageArgsDAO.model_json_schema()["properties"]["reply_to_message_id"]["minimum"] == 1
    )

    assert TelegramSearchMessagesArgsDAO(query=" news ", chat_id=5, from_message_id=9).query == "news"
    for invalid_search_arguments in (
        {"query": "news", "chat_id": 5, "chat_list": "main"},
        {"query": "news", "chat_id": 5, "offset_date": 10},
        {"query": "news", "from_message_id": 9},
        {"query": "   "},
        {"query": "news", "offset_date": 2_147_483_648},
    ):
        with pytest.raises(pydantic.ValidationError):
            TelegramSearchMessagesArgsDAO.model_validate(invalid_search_arguments)


def _build_session_client(
    *,
    tmp_path: Path,
    transport: FakeTdlibTransport,
    receiver: TdlibGlobalReceiver,
    lock_manager: ConnectorLockManager,
    request_timeout_seconds: float = 2.0,
) -> TdlibSessionClient:
    """Build a session client over a private real session directory."""
    connection_id: str = str(uuid4())
    session_dir: Path = tmp_path / "sessions" / connection_id
    for session_subdir in (session_dir / "db", session_dir / "files"):
        session_subdir.mkdir(parents=True, mode=0o700)
    return TdlibSessionClient(
        transport=transport,
        receiver=receiver,
        lock_manager=lock_manager,
        connection_id=connection_id,
        session_dir=session_dir,
        session_key=_SESSION_KEY,
        credential_version=1,
        config=TelegramTdlibConfigDAO(api_id=999999, api_hash=_API_HASH),
        request_timeout_seconds=request_timeout_seconds,
        close_timeout_seconds=0.5,
    )


async def test_process_global_runtime_two_adapters_ordering_and_single_log_init(tmp_path: Path) -> None:
    """Route two clients on one receiver in FIFO order, pop cancelled requests and join after the last close."""
    transport: FakeTdlibTransport = FakeTdlibTransport(account=FakeTelegramAccount())
    receiver: TdlibGlobalReceiver = TdlibGlobalReceiver(transport=transport, receive_timeout_seconds=0.02)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=tmp_path / "locks")
    first_client: TdlibSessionClient = _build_session_client(
        tmp_path=tmp_path, transport=transport, receiver=receiver, lock_manager=lock_manager
    )
    second_client: TdlibSessionClient = _build_session_client(
        tmp_path=tmp_path, transport=transport, receiver=receiver, lock_manager=lock_manager
    )
    for session_client in (first_client, second_client):
        await session_client.acquire_session_lease()
        await session_client.open_and_verify_version()
    assert transport.request_types() == ["getCurrentState", "getCurrentState"]
    assert receiver.active_client_ids() == frozenset({1, 2})
    assert transport.executed_requests == []

    first_results, second_results = await asyncio.gather(
        asyncio.gather(*(first_client.send_request(payload={"@type": "getMe"}) for _ in range(5))),
        asyncio.gather(*(second_client.send_request(payload={"@type": "getMe"}) for _ in range(5))),
    )
    assert [user["@client_id"] for user in (*first_results, *second_results)] == [1] * 5 + [2] * 5
    for update_number in range(3):
        transport.push_update(client_id=2, update={"@type": "updateOption", "name": f"probe_{update_number}"})
    assert (await second_client.send_request(payload={"@type": "getMe"}))["@type"] == "user"

    transport.account.version = "1.8.6"
    mismatched_client: TdlibSessionClient = _build_session_client(
        tmp_path=tmp_path, transport=transport, receiver=receiver, lock_manager=lock_manager
    )
    await mismatched_client.acquire_session_lease()
    with pytest.raises(ConnectorConfigError) as version_error:
        await mismatched_client.open_and_verify_version()
    assert version_error.value.error_code == "unsupported_tdlib_version"
    await mismatched_client.close()
    assert "setTdlibParameters" not in transport.request_types()

    timed_out_client: TdlibSessionClient = _build_session_client(
        tmp_path=tmp_path,
        transport=transport,
        receiver=receiver,
        lock_manager=lock_manager,
        request_timeout_seconds=0.1,
    )
    transport.account.version = "1.8.0"
    await timed_out_client.acquire_session_lease()
    await timed_out_client.open_and_verify_version()
    with pytest.raises(ConnectorTransportError) as timeout_error:
        await timed_out_client.send_request(payload={"@type": "getOption", "name": "version"})
    assert timeout_error.value.error_code == "tdlib_request_timeout"
    cancelled_request: asyncio.Task[dict[str, object]] = asyncio.create_task(
        timed_out_client.send_request(payload={"@type": "getOption", "name": "version"})
    )
    await asyncio.sleep(0.01)
    cancelled_request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_request
    assert timed_out_client.pending_request_count() == 0
    await timed_out_client.close()

    await first_client.close()
    assert receiver.active_client_ids() == frozenset({2})
    assert receiver.is_receiving()
    assert (await second_client.send_request(payload={"@type": "getMe"}))["@client_id"] == 2
    await second_client.close()
    assert receiver.active_client_ids() == frozenset()
    assert not receiver.is_receiving()
    assert transport.request_types().count("close") == 4
