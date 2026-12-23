"""Opt-in real libtdjson v1.8.0 ABI check; never claimed by the offline fake-transport suite."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import pytest

from src.connectors.adapters.telegram_tdlib.client import TdlibSessionClient
from src.connectors.adapters.telegram_tdlib.config import TelegramTdlibConfigDAO
from src.connectors.adapters.telegram_tdlib.transport import TdlibNativeRuntimeRegistry
from src.connectors.locks import ConnectorLockManager

_API_HASH: str = "0123456789abcdef0123456789abcdef"

pytestmark = [
    pytest.mark.tdlib_native,
    pytest.mark.ci_excluded(reason="needs a host CI does not have"),
    pytest.mark.skipif(
        os.environ.get("SLO_RUN_TDLIB_NATIVE_TESTS") != "1",
        reason="opt-in: set SLO_RUN_TDLIB_NATIVE_TESTS=1 on a host with pinned libtdjson v1.8.0",
    ),
]


async def test_real_pinned_v180_ctypes_abi_preinit_version_native_db_and_close(tmp_path: Path) -> None:
    """Load real libtdjson once, gate on v1.8.0 before init, create a native DB and close two clients."""
    library_path_value: Optional[str] = os.environ.get("SLO_TELEGRAM_TDLIB_LIBRARY_PATH")
    library_path: Optional[Path] = Path(library_path_value) if library_path_value else None
    transport, receiver = TdlibNativeRuntimeRegistry.acquire(library_path=library_path)
    assert TdlibNativeRuntimeRegistry.acquire(library_path=library_path) == (transport, receiver)
    lock_manager: ConnectorLockManager = ConnectorLockManager(locks_dir=tmp_path / "locks")
    session_clients: list[TdlibSessionClient] = []
    for client_number in range(2):
        session_dir: Path = tmp_path / "sessions" / f"client-{client_number}"
        for session_subdir in (session_dir / "db", session_dir / "files"):
            session_subdir.mkdir(parents=True, mode=0o700)
        session_client: TdlibSessionClient = TdlibSessionClient(
            transport=transport,
            receiver=receiver,
            lock_manager=lock_manager,
            connection_id=f"0000000{client_number}-0000-4000-8000-000000000000",
            session_dir=session_dir,
            session_key=f"{client_number:02x}" * 32,
            credential_version=1,
            config=TelegramTdlibConfigDAO(api_id=999999, api_hash=_API_HASH),
            close_timeout_seconds=10.0,
        )
        await session_client.acquire_session_lease()
        await session_client.open_and_verify_version()
        session_clients.append(session_client)
    assert len(receiver.active_client_ids()) == 2
    for session_client in session_clients:
        await session_client.send_request(payload={"@type": "getAuthorizationState"})
    for session_client in session_clients:
        await session_client.close()
    assert receiver.active_client_ids() == frozenset()
