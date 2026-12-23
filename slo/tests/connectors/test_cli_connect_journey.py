"""Real CLI journeys for connector OAuth and persisted lifecycle commands."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest

from tests.connectors._fakes import StubIdentityProvider

_REPO_ROOT: Path = Path(__file__).resolve().parents[2]
_ADAPTER_REFERENCE: str = "tests.connectors._fakes:FakeOAuthConnector"


async def _start_cli_process(
    *, environment: dict[str, str], arguments: tuple[str, ...]
) -> asyncio.subprocess.Process:
    """Run one real CLI invocation under the current Python interpreter."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "src.cli",
        *arguments,
        cwd=str(_REPO_ROOT),
        env=environment,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


def _assert_cli_output_is_secret_free(*, output: str) -> None:
    """Reject synthetic credentials and OAuth codes in captured CLI output."""
    for secret_marker in (
        "fake-client-secret",
        "stub-code-",
        "stub-access-token-",
        "stub-refresh-token-",
    ):
        assert secret_marker not in output


async def _complete_cli_oauth(
    *, process: asyncio.subprocess.Process, identity_provider: StubIdentityProvider
) -> str:
    """Drive the printed authorize URL through the test IdP and await the CLI exit."""
    try:
        if process.stdout is None:
            raise AssertionError("CLI stdout was not captured")
        authorize_line: Optional[str] = None
        async with asyncio.timeout(30.0):
            while True:
                output_line: bytes = await process.stdout.readline()
                if not output_line:
                    break
                output_text: str = output_line.decode("utf-8", errors="replace").strip()
                if output_text.startswith("authorize_url: "):
                    authorize_line = output_text.removeprefix("authorize_url: ")
                    break
        if authorize_line is None:
            stdout_tail, stderr_tail = await process.communicate()
            raise AssertionError(
                f"CLI did not print an authorize URL; stdout={stdout_tail!r} stderr={stderr_tail!r}"
            )
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=authorize_line, allow_redirects=True) as response:
                assert response.status == 200
                callback_query: dict[str, list[str]] = parse_qs(urlsplit(str(response.url)).query)
        stdout_tail, stderr = await process.communicate()
        captured_output: str = stdout_tail.decode("utf-8", errors="replace") + stderr.decode(
            "utf-8", errors="replace"
        )
        assert callback_query["code"][0] not in captured_output
        assert callback_query["state"][0] not in captured_output
        _assert_cli_output_is_secret_free(output=captured_output)
        return captured_output
    finally:
        await _stop_cli_process_if_running(process=process)


async def _run_cli_process(*, environment: dict[str, str], arguments: tuple[str, ...]) -> tuple[int, str]:
    """Run a non-interactive CLI command and return its exit code and safe output."""
    process: asyncio.subprocess.Process = await _start_cli_process(
        environment=environment, arguments=arguments
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30.0)
        output: str = stdout.decode("utf-8", errors="replace") + stderr.decode("utf-8", errors="replace")
        _assert_cli_output_is_secret_free(output=output)
        return process.returncode or 0, output
    finally:
        await _stop_cli_process_if_running(process=process)


async def _stop_cli_process_if_running(*, process: asyncio.subprocess.Process) -> None:
    """Kill and reap a CLI child that outlives a failed or timed-out assertion."""
    if process.returncode is not None:
        return
    process.kill()
    await process.wait()
    await process.communicate()


@pytest.mark.asyncio
async def test_cli_connect_restart_refresh_and_revoke_custom_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persist OAuth state and operate on it from independent CLI processes."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir()
    assert connectors_dir.resolve().is_relative_to(tmp_path.resolve())
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    async with StubIdentityProvider() as identity_provider:
        environment: dict[str, str] = {
            **os.environ,
            "SLO_CONNECTORS_DIR": str(connectors_dir),
            "FAKE_CONNECTOR_IDP_URL": identity_provider.base_url,
            "PYTHONPATH": str(_REPO_ROOT),
        }
        for graphical_variable in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
            environment.pop(graphical_variable, None)

        connect_process: asyncio.subprocess.Process = await _start_cli_process(
            environment=environment,
            arguments=("connect", "fake_oauth", "--adapter", _ADAPTER_REFERENCE),
        )
        connect_output: str = await _complete_cli_oauth(
            process=connect_process, identity_provider=identity_provider
        )
        assert connect_process.returncode == 0
        assert "stub-access-token" not in connect_output
        assert "stub-refresh-token" not in connect_output
        database_path: Path = connectors_dir / "connectors.db"
        assert stat.S_IMODE(database_path.stat().st_mode) == 0o600
        with sqlite3.connect(database_path) as database_connection:
            binding_row: tuple[object, ...] | None = database_connection.execute(
                "SELECT connector_id, adapter_ref FROM connector_bindings WHERE connector_id = ?",
                ("fake_oauth",),
            ).fetchone()
            assert binding_row == ("fake_oauth", _ADAPTER_REFERENCE)
            credential_row: tuple[object, ...] | None = database_connection.execute(
                "SELECT access_token, refresh_token FROM provider_credentials"
            ).fetchone()
            assert credential_row == ("stub-access-token-0001", "stub-refresh-token-0001")

        status_exit, status_output = await _run_cli_process(
            environment=environment, arguments=("connector", "status", "fake_oauth")
        )
        assert status_exit == 0
        assert "fake_oauth" in status_output and "connected" in status_output
        assert "stub-access-token" not in status_output

        refresh_exit, refresh_output = await _run_cli_process(
            environment=environment, arguments=("connector", "refresh", "fake_oauth")
        )
        assert refresh_exit == 0, refresh_output
        with sqlite3.connect(database_path) as database_connection:
            credential_version: int = int(
                database_connection.execute("SELECT credential_version FROM provider_connections").fetchone()[
                    0
                ]
            )
            assert credential_version == 2

        disconnect_exit, disconnect_output = await _run_cli_process(
            environment=environment, arguments=("connector", "disconnect", "fake_oauth")
        )
        assert disconnect_exit == 0, disconnect_output
        with sqlite3.connect(database_path) as database_connection:
            assert database_connection.execute("SELECT 1 FROM connector_bindings").fetchone() is None

        reconnect_process: asyncio.subprocess.Process = await _start_cli_process(
            environment=environment,
            arguments=("connect", "fake_oauth", "--adapter", _ADAPTER_REFERENCE),
        )
        reconnect_output: str = await _complete_cli_oauth(
            process=reconnect_process, identity_provider=identity_provider
        )
        assert reconnect_process.returncode == 0
        assert "stub-access-token" not in reconnect_output
        revoke_exit, revoke_output = await _run_cli_process(
            environment=environment, arguments=("connector", "revoke", "fake_oauth")
        )
        assert revoke_exit == 0, revoke_output
        with sqlite3.connect(database_path) as database_connection:
            assert database_connection.execute("SELECT 1 FROM provider_connections").fetchone() is None

        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=f"{identity_provider.base_url}/stats") as response:
                stats: dict[str, int] = await response.json()
        assert stats["authorization_grants"] == 2
        assert stats["refresh_grants"] == 1
        assert stats["revocations"] == 1


@pytest.mark.asyncio
async def test_cli_rejects_unknown_invalid_and_activating_custom_adapters_before_database_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject unresolved custom adapters before opening connector persistence."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir()
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    activation_path: Path = tmp_path / "activation.marker"
    environment: dict[str, str] = {
        **os.environ,
        "PYTHONPATH": str(_REPO_ROOT),
        "SLO_CONNECTORS_DIR": str(connectors_dir),
        "FAKE_CONNECTOR_ACTIVATION_PATH": str(activation_path),
    }
    for graphical_variable in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
        environment.pop(graphical_variable, None)

    unknown_exit, unknown_output = await _run_cli_process(
        environment=environment, arguments=("connect", "missing_connector")
    )
    assert unknown_exit == 2, unknown_output
    assert not (connectors_dir / "connectors.db").exists()

    invalid_exit, invalid_output = await _run_cli_process(
        environment=environment,
        arguments=("connect", "fake_oauth", "--adapter", "not-a-valid-adapter-reference"),
    )
    assert invalid_exit == 2, invalid_output
    assert not (connectors_dir / "connectors.db").exists()

    activating_exit, activating_output = await _run_cli_process(
        environment=environment,
        arguments=(
            "connect",
            "different_connector",
            "--adapter",
            "tests.connectors._fakes:ActivatingConstructorConnector",
        ),
    )
    assert activating_exit == 2, activating_output
    assert activation_path.read_text(encoding="utf-8") == "constructed"
    assert not (connectors_dir / "connectors.db").exists()


@pytest.mark.asyncio
async def test_cli_experimental_eligibility_stays_before_database_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report built-in eligibility and reject connect without creating the database."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir()
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    environment: dict[str, str] = {
        **os.environ,
        "PYTHONPATH": str(_REPO_ROOT),
        "SLO_CONNECTORS_DIR": str(connectors_dir),
    }
    environment.pop("SLO_CONNECTOR_WHATSAPP_EXPERIMENTAL", None)

    status_exit, status_output = await _run_cli_process(
        environment=environment, arguments=("connector", "status", "whatsapp_experimental")
    )
    assert status_exit == 0
    assert "disabled_by_default" in status_output
    assert not (connectors_dir / "connectors.db").exists()

    connect_exit, connect_output = await _run_cli_process(
        environment=environment, arguments=("connect", "whatsapp_experimental")
    )
    assert connect_exit == 4, connect_output
    assert "disabled_by_default" in connect_output
    assert not (connectors_dir / "connectors.db").exists()


@pytest.mark.asyncio
async def test_cli_non_tty_session_auth_exits_two_without_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject interactive local-session auth without persisting a binding."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir()
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(connectors_dir))
    environment: dict[str, str] = {
        **os.environ,
        "PYTHONPATH": str(_REPO_ROOT),
        "SLO_CONNECTORS_DIR": str(connectors_dir),
    }
    for graphical_variable in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
        environment.pop(graphical_variable, None)
    exit_code, output = await _run_cli_process(
        environment=environment,
        arguments=("connect", "fake_session", "--adapter", "tests.connectors._fakes:FakeSessionConnector"),
    )
    assert exit_code == 2, output
    assert "interactive_input_requires_tty" in output
    database_path: Path = connectors_dir / "connectors.db"
    assert database_path.exists()
    with sqlite3.connect(database_path) as database_connection:
        assert (
            database_connection.execute(
                "SELECT 1 FROM connector_bindings WHERE connector_id = ?", ("fake_session",)
            ).fetchone()
            is None
        )


def test_cli_preserves_primary_error_when_service_close_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Map the primary auth failure even when service cleanup also fails."""
    from src.cli.connector_dispatch import ConnectorDispatch, EXIT_AUTH
    from src.connectors.errors import ConnectorAuthError
    from src.connectors.service import ConnectorService

    async def fail_operation(service: ConnectorService) -> int:
        """Raise the explicit primary authentication error."""
        del service
        raise ConnectorAuthError("primary_auth_failure")

    async def fail_close(service: ConnectorService) -> None:
        """Raise a cleanup error without hiding the operation failure."""
        del service
        raise OSError("synthetic close failure")

    class FailedOperationService(ConnectorService):
        """Inject a concrete service type whose owned cleanup fails."""

        def __init__(self) -> None:
            """Retain no connector resources because the operation fails before service use."""

        async def close(self) -> None:
            """Fail cleanup after the operation's primary error has been captured."""
            raise OSError("synthetic close failure")

    def build_failed_operation_service() -> ConnectorService:
        """Build the service whose cleanup boundary is under test."""
        return FailedOperationService()

    exit_code: int = ConnectorDispatch.with_connector_service(
        operation=fail_operation,
        service_factory=build_failed_operation_service,
        close_service=fail_close,
    )
    assert exit_code == EXIT_AUTH
    captured_output = capsys.readouterr()
    assert "primary_auth_failure" in captured_output.err
    assert "synthetic close failure" not in captured_output.err


@pytest.mark.asyncio
async def test_connect_http_stores_config_equal_to_for_http_server_when_auth_is_none(
    tmp_path: Path,
) -> None:
    """Store the exact for_http_server config (ephemeral OAuth port) for an open HTTP MCP server."""
    import json

    from src.connectors.mcp.adapter import McpBindingConfigDAO
    from tests.connectors._mcp_conformance_server import McpConformanceServer

    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir()
    environment: dict[str, str] = {
        **os.environ,
        "PYTHONPATH": str(_REPO_ROOT),
        "SLO_CONNECTORS_DIR": str(connectors_dir),
    }
    async with McpConformanceServer() as conformance_server:
        exit_code, output = await _run_cli_process(
            environment=environment,
            arguments=("connect", "my_open", "--mcp-http", conformance_server.url, "--mcp-auth", "none"),
        )
        assert exit_code == 0, output
        with sqlite3.connect(connectors_dir / "connectors.db") as database_connection:
            (config_json,) = database_connection.execute(
                "SELECT config_json FROM connector_bindings WHERE connector_id = ?", ("my_open",)
            ).fetchone()
        expected_config: dict[str, object] = McpBindingConfigDAO.for_http_server(
            connector_id="my_open",
            display_name="my_open",
            url=conformance_server.url,
            auth_mode="none",
        ).model_dump(mode="json")
    stored_config: dict[str, object] = json.loads(config_json)
    assert stored_config == expected_config
    assert stored_config["server"]["oauth_redirect_port"] == 0  # type: ignore[index]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport_arguments",
    [("--mcp-http", "https://mcp.example/mcp"), ("--mcp-stdio", "true")],
    ids=["http", "stdio"],
)
async def test_connect_exits_2_without_traceback_or_database_when_mcp_auth_mode_is_unknown(
    tmp_path: Path, transport_arguments: tuple[str, str]
) -> None:
    """An unknown ``--mcp-auth`` is a validation error: exit 2, a safe input-error line, nothing created."""
    connectors_dir: Path = tmp_path / "connectors"
    connectors_dir.mkdir()
    environment: dict[str, str] = {
        **os.environ,
        "PYTHONPATH": str(_REPO_ROOT),
        "SLO_CONNECTORS_DIR": str(connectors_dir),
    }

    exit_code, output = await _run_cli_process(
        environment=environment,
        arguments=("connect", "my_server", *transport_arguments, "--mcp-auth", "bogus-mode"),
    )

    assert exit_code == 2, output
    assert "Traceback" not in output
    assert "connector input error:" in output and "literal_error" in output
    assert "bogus-mode" not in output
    assert not (connectors_dir / "connectors.db").exists()
