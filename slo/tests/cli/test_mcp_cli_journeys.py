"""``slo mcp`` journeys through the real Typer app, dispatch, service, SQLite and a real local MCP server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import sqlite3
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import pytest
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from mcp.types import Tool
from pydantic import ValidationError
from typer.testing import CliRunner, Result

from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.cli.app import app
from src.cli.connector_commands import ConnectorCliDependenciesDAO
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorService
from src.connectors.tools.factory import ConnectorToolFactory
from tests.connectors._mcp_conformance_server import McpConformanceServer
from tests.connectors.test_mcp_client import _ApprovingGate
from tests.connectors._v1_fixture_databases import (
    V1RowKind,
    build_v1_database,
    dump_logical_state,
)

_TABLES: tuple[str, ...] = (
    "provider_connections",
    "provider_credentials",
    "connector_bindings",
    "action_policies",
    "action_audit_log",
)
_TOKEN: str = "unique-token-9f3a7c1e5b"
_RUNNER: CliRunner = CliRunner()
_STANDARD_TOOL_COUNT: int = 9
_WITH_DICT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "filters": {"type": "object", "additionalProperties": True, "title": "Filters"},
        "since": {
            "anyOf": [{"type": "string", "format": "date-time"}, {"type": "null"}],
            "default": None,
            "title": "Since",
        },
    },
    "required": ["filters"],
    "title": "with_dictArguments",
}
_WITH_DICT_TOOL: Tool = Tool(name="with_dict", inputSchema=_WITH_DICT_SCHEMA)


class _ScriptedSecretCallbacks:
    """Browser-free stand-in for the hidden prompt: returns a scripted secret and records the request."""

    def __init__(self, *, secret: str) -> None:
        """Remember the secret to answer with."""
        self._secret: str = secret
        self.requested_field_names: list[str] = []

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """`add` never presents an authorization URL."""
        raise AssertionError("add must not present an authorization URL")

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Answer the hidden prompt."""
        self.requested_field_names.append(field_name)
        return self._secret

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """`add` never prompts for text."""
        raise AssertionError("add must not prompt for text")

    async def wait_for_manual_response(self) -> str:
        """`add` never waits for a pasted redirect."""
        raise AssertionError("add must not wait for a redirect")


@pytest.fixture
def connectors_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the CLI at a private, not yet existing connectors directory."""
    directory: Path = tmp_path / "connectors"
    monkeypatch.setenv("SLO_CONNECTORS_DIR", str(directory))
    return directory


async def _invoke(*args: str, dependencies: Optional[ConnectorCliDependenciesDAO] = None) -> Result:
    """Run the real app off the event loop so the local MCP server keeps serving."""
    return await asyncio.to_thread(
        _RUNNER.invoke, app, list(args), obj=dependencies or ConnectorCliDependenciesDAO()
    )


def _query(*, connectors_dir: Path, sql: str) -> list[tuple]:
    """Run one read query against the real connectors.db."""
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        return database.execute(sql).fetchall()


def _row_counts(*, connectors_dir: Path) -> dict[str, int]:
    """Count the rows of all five tables; empty when no database exists."""
    if not (connectors_dir / "connectors.db").exists():
        return {}
    return {
        table: _query(connectors_dir=connectors_dir, sql=f"SELECT COUNT(*) FROM {table}")[0][0]  # noqa: S608
        for table in _TABLES
    }


def _assert_nothing_saved(*, connectors_dir: Path) -> None:
    """Assert no server row exists in any table (the database itself may exist and be empty)."""
    assert set(_row_counts(connectors_dir=connectors_dir).values()) <= {0}


def _closed_local_port() -> int:
    """Return a loopback port nothing listens on."""
    probe: socket.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port: int = probe.getsockname()[1]
    probe.close()
    return port


def _flatten_help(*, text: str) -> str:
    """Join wrapped help text into one line: drop panel borders and collapse whitespace."""
    return " ".join(text.replace("│", " ").split())


def _localhost_url(*, server: McpConformanceServer) -> str:
    """Rewrite the server URL to ``localhost`` to exercise the loopback rule."""
    return server.url.replace("127.0.0.1", "localhost")


# ---------------------------------------------------------------------------------------------- slice 3


async def test_mcp_is_routed_as_subcommand_when_invoked_as_slo_mcp(connectors_dir: Path) -> None:
    """`slo mcp ...` reaches the mcp group, not the workdir argument."""
    group_help: Result = await _invoke("mcp", "--help")
    add_help: Result = await _invoke("mcp", "add", "--help")

    assert group_help.exit_code == 0, group_help.output
    assert "add" in group_help.output
    assert add_help.exit_code == 0, add_help.output
    assert "--header" in add_help.output
    assert "--token-prompt" in add_help.output
    assert "visible in `ps` and your shell history; prefer --token-prompt" in _flatten_help(
        text=add_help.output
    )


async def test_add_marks_server_connected_with_tools_when_server_is_open(connectors_dir: Path) -> None:
    """An open server is saved connected with auth method none and its tools cached."""
    async with McpConformanceServer() as server:
        result: Result = await _invoke("mcp", "add", "--transport", "http", "my-server", server.url)

    assert result.exit_code == 0, result.output
    lines: list[str] = result.stdout.splitlines()
    assert lines[0] == 'Added MCP server "my-server" (connector_id: my_server)'
    assert lines[1] == "status: connected"
    assert lines[2].startswith("tools: ") and int(lines[2].removeprefix("tools: ")) > 0
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT auth_method, status FROM provider_connections"
    ) == [("none", "connected")]
    assert _query(
        connectors_dir=connectors_dir,
        sql="SELECT access_token, refresh_token, extra_secrets_json FROM provider_credentials",
    ) == [(None, None, "{}")]


async def test_add_saves_server_as_needs_login_when_server_is_protected(connectors_dir: Path) -> None:
    """A 401 server is saved pending: needs_login, no error code, expected oauth_mcp, empty credential."""
    async with McpConformanceServer(oauth=True) as server:
        result: Result = await _invoke("mcp", "add", "--transport", "http", "my-server", server.url)

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        'Added MCP server "my-server" (connector_id: my_server)',
        "status: needs_login",
        "next: slo mcp login my-server",
    ]
    assert _query(
        connectors_dir=connectors_dir,
        sql="SELECT status, last_error_code, auth_method FROM provider_connections",
    ) == [("needs_login", None, "oauth_mcp")]
    assert _query(
        connectors_dir=connectors_dir,
        sql="SELECT access_token, refresh_token, session_key, extra_secrets_json FROM provider_credentials",
    ) == [(None, None, None, "{}")]
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT cached_actions_json FROM connector_bindings"
    ) == [("[]",)]


async def test_add_fails_and_saves_nothing_when_server_is_unreachable(connectors_dir: Path) -> None:
    """A closed port exits 1 with mcp_transport_unavailable and saves nothing."""
    result: Result = await _invoke(
        "mcp", "add", "--transport", "http", "dead", f"http://127.0.0.1:{_closed_local_port()}/mcp/"
    )

    assert result.exit_code == 1
    assert result.stderr.strip() == "connector error: mcp_transport_unavailable"
    _assert_nothing_saved(connectors_dir=connectors_dir)


async def test_add_fails_and_saves_nothing_when_tls_handshake_fails(connectors_dir: Path) -> None:
    """An https URL on a plain-http server's port exits 1 and saves nothing."""
    async with McpConformanceServer() as server:
        result: Result = await _invoke(
            "mcp", "add", "--transport", "http", "tls", server.url.replace("http://", "https://")
        )

    assert result.exit_code == 1, result.output
    assert result.stderr == "connector error: mcp_transport_unavailable\n"
    _assert_nothing_saved(connectors_dir=connectors_dir)


@pytest.mark.parametrize(
    ("refusal", "expected_code"),
    [((500, b""), "mcp_http_rejected"), ((403, b""), "mcp_http_forbidden")],
)
async def test_add_fails_and_saves_nothing_when_server_answers_5xx_or_403(
    connectors_dir: Path, refusal: tuple[int, bytes], expected_code: str
) -> None:
    """A 5xx or plain 403 exits 1 with its code and saves nothing."""
    async with McpConformanceServer() as server:
        server.refuse_posts_with = refusal
        result: Result = await _invoke("mcp", "add", "--transport", "http", "refused", server.url)

    assert result.exit_code == 1, result.output
    assert result.stderr.strip() == f"connector error: {expected_code}"
    _assert_nothing_saved(connectors_dir=connectors_dir)


async def test_add_upgrades_v1_database_and_writes_backup_but_saves_no_server_when_probe_fails(
    connectors_dir: Path,
) -> None:
    """A failed add on a v1 file still upgrades it and writes one backup; no row is added or changed."""
    connectors_dir.mkdir(mode=0o700)
    database_path: Path = connectors_dir / "connectors.db"
    build_v1_database(database_path=database_path, kinds=(V1RowKind.CONNECTED_OAUTH_MCP,))
    before = dump_logical_state(database_path=database_path)

    result: Result = await _invoke(
        "mcp", "add", "--transport", "http", "dead", f"http://127.0.0.1:{_closed_local_port()}/mcp/"
    )

    assert result.exit_code == 1, result.output
    assert dump_logical_state(database_path=database_path) == before
    assert _query(connectors_dir=connectors_dir, sql="PRAGMA user_version") == [(2,)]
    assert len(list(connectors_dir.glob("connectors.db.pre-v2-*"))) == 1


async def test_add_fails_with_exit_3_and_saves_nothing_when_server_demands_scope(
    connectors_dir: Path,
) -> None:
    """A 403 insufficient_scope exits 3 and saves nothing."""
    async with McpConformanceServer() as server:
        server.refuse_posts_with = (403, b'Bearer error="insufficient_scope"')
        result: Result = await _invoke("mcp", "add", "--transport", "http", "scoped", server.url)

    assert result.exit_code == 3, result.output
    assert result.stderr.strip() == "connector error: mcp_http_insufficient_scope"
    _assert_nothing_saved(connectors_dir=connectors_dir)


async def test_add_skips_unusable_tools_with_a_warning_and_saves_the_usable_ones(
    connectors_dir: Path,
) -> None:
    """An invalid schema or a remote ``$ref`` skips only that tool; the server is saved with the rest."""
    remote_reference_tool: Tool = Tool(
        name="remote-ref",
        inputSchema={"type": "object", "properties": {"x": {"$ref": "https://example.test/schema"}}},
    )
    async with McpConformanceServer(bad_schema=True, extra_tools=(remote_reference_tool,)) as server:
        result: Result = await _invoke("mcp", "add", "--transport", "http", "badschema", server.url)
        get_result: Result = await _invoke("mcp", "get", "badschema")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[1:3] == ["status: connected", f"tools: {_STANDARD_TOOL_COUNT}"]
    assert result.stderr.splitlines() == [
        'connector warning: skipped MCP tool "sample-bad-schema": unsupported_input_schema '
        "(allOf: [] should be non-empty)",
        'connector warning: skipped MCP tool "remote-ref": unsupported_input_schema '
        "($ref is not local: https://example.test/schema)",
    ]
    assert f"tools: {_STANDARD_TOOL_COUNT}" in get_result.stdout.splitlines()
    cached_actions_json: str = _query(
        connectors_dir=connectors_dir, sql="SELECT cached_actions_json FROM connector_bindings"
    )[0][0]
    cached_tool_names: set[str] = {action["upstream_tool_name"] for action in json.loads(cached_actions_json)}
    assert "sample-bad-schema" not in cached_tool_names and "remote-ref" not in cached_tool_names


async def test_add_accepts_sdk_dict_and_optional_datetime_schema_and_caches_it_unchanged(
    connectors_dir: Path,
) -> None:
    """The SDK's ``dict[str, Any]`` and ``datetime | None`` schema is saved with its keywords intact."""
    async with McpConformanceServer(extra_tools=(_WITH_DICT_TOOL,)) as server:
        result: Result = await _invoke("mcp", "add", "--transport", "http", "demo", server.url)
        get_result: Result = await _invoke("mcp", "get", "demo")

    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert f"tools: {_STANDARD_TOOL_COUNT + 1}" in get_result.stdout.splitlines()
    cached_actions: list[dict[str, object]] = json.loads(
        _query(connectors_dir=connectors_dir, sql="SELECT cached_actions_json FROM connector_bindings")[0][0]
    )
    with_dict_action: dict[str, object] = next(
        action for action in cached_actions if action["upstream_tool_name"] == "with_dict"
    )
    assert with_dict_action["input_json_schema"] == _WITH_DICT_SCHEMA


async def test_sdk_schema_tool_validates_arguments_before_calling_the_server(connectors_dir: Path) -> None:
    """The built tool rejects bad arguments without a server call and sends valid ones unchanged."""
    async with McpConformanceServer(extra_tools=(_WITH_DICT_TOOL,)) as server:
        result: Result = await _invoke("mcp", "add", "--transport", "http", "demo", server.url)
        assert result.exit_code == 0, result.output
        service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            with_dict_tool: BaseTool = next(
                tool
                for tool in ConnectorToolFactory.build_active_tools(
                    service=service, gate_holder=ConfirmationGateHolder(gate=_ApprovingGate())
                )
                if tool.name == "demo_with_dict"
            )
            call_config: RunnableConfig = RunnableConfig(configurable={"slo_tool_call_id": "call-with-dict"})
            for invalid_arguments in ({"since": None}, {"filters": "not-an-object"}):
                with pytest.raises(ValidationError):
                    await with_dict_tool.ainvoke(invalid_arguments, config=call_config)
            assert server.tool_call_count == 0

            tool_output: object = await with_dict_tool.ainvoke(
                {"filters": {"status": "open", "limit": 5}, "since": None}, config=call_config
            )
        finally:
            await service.close()

    assert server.tool_call_count == 1
    assert isinstance(tool_output, str)
    assert json.loads(tool_output)["data"]["filters"] == {"status": "open", "limit": 5}


async def test_add_stores_ephemeral_oauth_callback_port_when_server_is_saved(connectors_dir: Path) -> None:
    """New servers store oauth_redirect_port 0."""
    async with McpConformanceServer(oauth=True) as server:
        result: Result = await _invoke("mcp", "add", "--transport", "http", "my-server", server.url)

    assert result.exit_code == 0, result.output
    config_json: str = _query(
        connectors_dir=connectors_dir, sql="SELECT config_json FROM connector_bindings"
    )[0][0]
    assert '"oauth_redirect_port":0' in config_json.replace(" ", "")


@pytest.mark.parametrize("transport", ["sse", "stdio"])
async def test_add_exits_2_without_creating_database_when_transport_is_unsupported(
    connectors_dir: Path, transport: str
) -> None:
    """Other transports are refused before any I/O."""
    result: Result = await _invoke(
        "mcp", "add", "--transport", transport, "my-server", "https://x.example/mcp"
    )

    assert result.exit_code == 2
    assert result.stderr.strip() == "connector error: mcp_transport_unsupported"
    assert not connectors_dir.exists()


@pytest.mark.parametrize("second_name", ["my_server", "My-Server"])
async def test_add_exits_2_when_name_aliases_an_existing_server(
    connectors_dir: Path, second_name: str
) -> None:
    """A second spelling of a saved id exits 2 and the server is never asked."""
    async with McpConformanceServer() as server:
        first: Result = await _invoke("mcp", "add", "--transport", "http", "my-server", server.url)
        requests_after_first: int = server.list_tools_count
        second: Result = await _invoke("mcp", "add", "--transport", "http", second_name, server.url)

        assert server.list_tools_count == requests_after_first
    assert first.exit_code == 0, first.output
    assert second.exit_code == 2
    assert second.stderr.strip() == "connector error: connector_already_registered"
    assert _row_counts(connectors_dir=connectors_dir)["connector_bindings"] == 1


@pytest.mark.parametrize("reserved_name", ["gmail", "google"])
async def test_add_exits_2_when_name_is_reserved(connectors_dir: Path, reserved_name: str) -> None:
    """A built-in connector id or provider key exits 2 and the server is never asked."""
    async with McpConformanceServer() as server:
        result: Result = await _invoke("mcp", "add", "--transport", "http", reserved_name, server.url)

        assert server.list_tools_count == 0
    assert result.exit_code == 2
    assert result.stderr.strip() == "connector error: connector_id_reserved"
    _assert_nothing_saved(connectors_dir=connectors_dir)


@pytest.mark.parametrize("invalid_name", ["1abc", "a", "has space", "x" * 49])
async def test_add_exits_2_when_name_is_invalid(connectors_dir: Path, invalid_name: str) -> None:
    """A bad name exits 2 before any I/O."""
    result: Result = await _invoke("mcp", "add", "--transport", "http", invalid_name, "https://x.example/mcp")

    assert result.exit_code == 2
    assert result.stderr.strip() == "connector error: mcp_server_name_invalid"
    assert not connectors_dir.exists()


@pytest.mark.parametrize("unsafe_url", ["http://remote.example/mcp", "https://x.example/mcp?token=abc"])
async def test_add_exits_2_and_persists_nothing_when_url_is_unsafe(
    connectors_dir: Path, unsafe_url: str
) -> None:
    """A non-loopback http URL or a URL carrying a secret exits 2 and saves nothing."""
    result: Result = await _invoke("mcp", "add", "--transport", "http", "unsafe", unsafe_url)

    assert result.exit_code == 2, result.output
    assert result.stderr == "connector error: secret_in_mcp_server_config\n"
    assert not connectors_dir.exists()


async def test_add_stores_no_secret_values_when_server_is_saved(connectors_dir: Path) -> None:
    """The saved config holds no header, token or credential key."""
    async with McpConformanceServer() as server:
        result: Result = await _invoke("mcp", "add", "--transport", "http", "my-server", server.url)

    assert result.exit_code == 0, result.output
    config_json: str = _query(
        connectors_dir=connectors_dir, sql="SELECT config_json FROM connector_bindings"
    )[0][0].lower()
    for forbidden in ("authorization", "header", "token", "secret", "password"):
        assert forbidden not in config_json.replace("api_token", "").replace("oauth_mcp", "")


async def test_add_saves_token_server_as_connected_when_header_token_is_accepted(
    connectors_dir: Path,
) -> None:
    """The user's example: a localhost URL plus a Bearer header saves a connected api_token server."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        result: Result = await _invoke(
            "mcp",
            "add",
            "--transport",
            "http",
            "quantsnap",
            _localhost_url(server=server),
            "--header",
            f"Authorization: Bearer {_TOKEN}",
        )

        assert server.observed_list_authorization == [f"Bearer {_TOKEN}"]
    assert result.exit_code == 0, result.output
    lines: list[str] = result.stdout.splitlines()
    assert lines[0] == 'Added MCP server "quantsnap" (connector_id: quantsnap)'
    assert lines[1] == "status: connected"
    assert lines[2].startswith("tools: ") and int(lines[2].removeprefix("tools: ")) > 0
    assert lines[3] == "auth: api_token"
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT auth_method, status FROM provider_connections"
    ) == [("api_token", "connected")]
    assert '"auth_mode":"api_token"' in _query(
        connectors_dir=connectors_dir, sql="SELECT config_json FROM connector_bindings"
    )[0][0].replace(" ", "")
    assert _query(connectors_dir=connectors_dir, sql="SELECT access_token FROM provider_credentials") == [
        (_TOKEN,)
    ]
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT cached_actions_json FROM connector_bindings"
    ) != [("[]",)]


@pytest.mark.parametrize("scenario", ["401", "403", "oauth_only_server"])
async def test_add_exits_3_and_saves_nothing_when_token_is_rejected_with_401_or_403(
    connectors_dir: Path, scenario: str
) -> None:
    """A rejected token exits 3 with only the code on stderr; an OAuth-only server starts no OAuth."""
    server: McpConformanceServer = (
        McpConformanceServer(oauth=True)
        if scenario == "oauth_only_server"
        else McpConformanceServer(required_bearer_token="some-other-token")
    )
    async with server:
        if scenario == "403":
            server.rejection_status = 403
        result: Result = await _invoke(
            "mcp",
            "add",
            "--transport",
            "http",
            "quantsnap",
            _localhost_url(server=server),
            "--header",
            f"Authorization: Bearer {_TOKEN}",
        )

        if server.authorization_server is not None:
            assert server.authorization_server.clients == {}
    assert result.exit_code == 3, result.output
    assert result.stderr == "connector error: mcp_api_token_rejected\n"
    _assert_nothing_saved(connectors_dir=connectors_dir)


@pytest.mark.parametrize(
    ("header", "expected_code"),
    [
        ("Authorization Bearer secretvalue", "mcp_header_invalid"),
        (": Bearer secretvalue", "mcp_header_invalid"),
        ("Authorization:", "mcp_header_invalid"),
        ("Authorization: Bearer", "mcp_header_invalid"),
        ("authorization: bearer", "mcp_header_invalid"),
        ("X-Api-Key: secretvalue", "mcp_header_unsupported"),
        ("Authorization: Basic c2VjcmV0dmFsdWU=", "mcp_header_unsupported"),
        ("Authorization: Bearer secretvalue extra", "mcp_header_unsupported"),
    ],
)
async def test_add_exits_2_and_saves_nothing_when_header_is_malformed_or_unsupported(
    connectors_dir: Path, header: str, expected_code: str
) -> None:
    """A bad header exits 2 before any I/O: no request, no database, and the value is never echoed."""
    async with McpConformanceServer() as server:
        result: Result = await _invoke(
            "mcp",
            "add",
            "--transport",
            "http",
            "quantsnap",
            _localhost_url(server=server),
            "--header",
            header,
        )

        assert server.list_tools_count == 0
    assert result.exit_code == 2, result.output
    assert result.stderr == f"connector error: {expected_code}\n"
    assert "secretvalue" not in result.output
    assert not connectors_dir.exists()


async def test_add_exits_2_when_header_and_token_prompt_are_both_given(connectors_dir: Path) -> None:
    """Two token sources exit 2 before any I/O."""
    result: Result = await _invoke(
        "mcp",
        "add",
        "quantsnap",
        "http://localhost:1/mcp/",
        "--header",
        f"Authorization: Bearer {_TOKEN}",
        "--token-prompt",
    )

    assert result.exit_code == 2
    assert result.stderr.strip() == "connector error: mcp_token_source_conflict"
    assert not connectors_dir.exists()


async def test_add_exits_2_and_never_sends_token_when_url_is_plain_http_to_remote_host(
    connectors_dir: Path,
) -> None:
    """A token for a non-loopback http URL is refused by the URL guard before any request."""
    result: Result = await _invoke(
        "mcp",
        "add",
        "quantsnap",
        "http://remote.example/mcp",
        "--header",
        f"Authorization: Bearer {_TOKEN}",
    )

    assert result.exit_code == 2
    assert result.stderr.strip() == "connector error: secret_in_mcp_server_config"
    assert _TOKEN not in result.output
    assert not connectors_dir.exists()


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "rejected"])
async def test_add_never_prints_or_stores_token_outside_credentials_when_token_server_is_saved(
    connectors_dir: Path, caplog: pytest.LogCaptureFixture, accepted: bool
) -> None:
    """The token appears only in provider_credentials.access_token: not in other columns, output or logs."""
    caplog.set_level("DEBUG")
    async with McpConformanceServer(required_bearer_token=_TOKEN if accepted else "other-token") as server:
        result: Result = await _invoke(
            "mcp",
            "add",
            "--transport",
            "http",
            "quantsnap",
            _localhost_url(server=server),
            "--header",
            f"Authorization: Bearer {_TOKEN}",
        )

    assert result.exit_code == (0 if accepted else 3), result.output
    assert _TOKEN not in result.stdout
    assert _TOKEN not in result.stderr
    assert _TOKEN not in caplog.text
    if not accepted:
        _assert_nothing_saved(connectors_dir=connectors_dir)
        return
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        for table in _TABLES:
            for _, column, *_rest in database.execute(f"PRAGMA table_info({table})").fetchall():  # noqa: S608
                if (table, column) == ("provider_credentials", "access_token"):
                    continue
                leaked = database.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE CAST({column} AS TEXT) LIKE ?",  # noqa: S608
                    (f"%{_TOKEN}%",),
                ).fetchone()[0]
                assert leaked == 0, f"{table}.{column}"


async def test_add_reads_token_from_hidden_prompt_when_token_prompt_is_given(connectors_dir: Path) -> None:
    """--token-prompt asks through the prompt owner for field api_token, and the token is never in argv."""
    callbacks: _ScriptedSecretCallbacks = _ScriptedSecretCallbacks(secret=_TOKEN)
    arguments: tuple[str, ...] = ("mcp", "add", "--transport", "http", "quantsnap")
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        url: str = _localhost_url(server=server)
        assert _TOKEN not in (*arguments, url, "--token-prompt")
        result: Result = await _invoke(
            *arguments,
            url,
            "--token-prompt",
            dependencies=ConnectorCliDependenciesDAO(auth_callbacks_factory=lambda: callbacks),
        )

        assert server.observed_list_authorization == [f"Bearer {_TOKEN}"]
    assert result.exit_code == 0, result.output
    assert callbacks.requested_field_names == ["api_token"]
    assert _TOKEN not in result.output
    assert result.stdout.splitlines()[-1] == "auth: api_token"
    assert _query(connectors_dir=connectors_dir, sql="SELECT access_token FROM provider_credentials") == [
        (_TOKEN,)
    ]


async def test_add_exits_2_and_saves_nothing_when_token_prompt_is_given_without_a_terminal(
    connectors_dir: Path,
) -> None:
    """Without a TTY the real terminal prompt refuses, and nothing is saved."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        result: Result = await _invoke(
            "mcp", "add", "--transport", "http", "quantsnap", _localhost_url(server=server), "--token-prompt"
        )

        assert server.list_tools_count == 0
    assert result.exit_code == 2, result.output
    assert result.stderr.strip() == "connector error: interactive_input_requires_tty"
    _assert_nothing_saved(connectors_dir=connectors_dir)


async def test_add_without_token_still_probes_unauthenticated_when_no_token_option_is_given(
    connectors_dir: Path,
) -> None:
    """Without --header or --token-prompt, add sends no Authorization header (AC-1, AC-2 regression pin)."""
    async with McpConformanceServer() as open_server, McpConformanceServer(oauth=True) as protected_server:
        open_result: Result = await _invoke("mcp", "add", "--transport", "http", "open", open_server.url)
        protected_result: Result = await _invoke(
            "mcp", "add", "--transport", "http", "protected", protected_server.url
        )

        assert set(open_server.observed_list_authorization) == {""}
        # The protected server refuses at initialize, so it never sees a tools/list; none carried a header.
        assert not any(protected_server.observed_list_authorization)
    assert open_result.stdout.splitlines()[1] == "status: connected"
    assert protected_result.stdout.splitlines()[1] == "status: needs_login"


# ------------------------------------------------------------------------------------- slices 4, 5 and 8


async def _add_server_without_token(*, name: str, server: McpConformanceServer) -> None:
    """Save one server (open or protected) through the real `slo mcp add` with no token option."""
    result: Result = await _invoke("mcp", "add", "--transport", "http", name, server.url)
    assert result.exit_code == 0, result.output


async def _add_token_server(*, name: str, server: McpConformanceServer) -> None:
    """Save one token server through the real `slo mcp add --header` and require success."""
    result: Result = await _invoke(
        "mcp",
        "add",
        "--transport",
        "http",
        name,
        _localhost_url(server=server),
        "--header",
        f"Authorization: Bearer {_TOKEN}",
    )
    assert result.exit_code == 0, result.output


def _assert_token_traits_absent(*, output: str) -> None:
    """Assert the token, its 6-character prefix and its sha256 hex digest never appear (D18)."""
    assert _TOKEN not in output
    assert _TOKEN[:6] not in output
    assert hashlib.sha256(_TOKEN.encode()).hexdigest() not in output


def _stored_connection_id(*, connectors_dir: Path) -> str:
    """Return the only stored connection id."""
    return _query(connectors_dir=connectors_dir, sql="SELECT connection_id FROM provider_connections")[0][0]


async def test_get_shows_status_and_credential_location_without_secrets_when_server_exists(
    connectors_dir: Path,
) -> None:
    """`get` prints url, auth, status, tools, credential state, path and key; never a secret."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_server_without_token(name="my-server", server=server)
        result: Result = await _invoke("mcp", "get", "my-server")

        url: str = server.url
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        "name: my-server",
        "connector_id: my_server",
        "transport: http",
        f"url: {url}",
        "auth: oauth_mcp",
        "status: needs_login",
        "tools: 0",
        "credential_state: not_stored",
        "credential_store: connectors_db",
        f"credential_path: {(connectors_dir / 'connectors.db').resolve()}",
        f"credential_key: connection_id={_stored_connection_id(connectors_dir=connectors_dir)}",
        "credential_lookup_order: connectors_db",
        "next: slo mcp login my-server",
    ]
    assert result.stderr == ""


@pytest.mark.parametrize("typed_name", ["My_Server", "MY-SERVER", "my_server"])
async def test_get_finds_server_when_name_uses_other_case_or_hyphen(
    connectors_dir: Path, typed_name: str
) -> None:
    """Every spelling of one id finds the server and shows the display name it was added with."""
    async with McpConformanceServer() as server:
        await _add_server_without_token(name="my-server", server=server)
        result: Result = await _invoke("mcp", "get", typed_name)

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[:2] == ["name: my-server", "connector_id: my_server"]
    assert "credential_state: not_required" in result.stdout.splitlines()
    assert not any(line.startswith("next:") for line in result.stdout.splitlines())


async def test_get_exits_2_when_name_is_unknown(connectors_dir: Path) -> None:
    """A name with no saved server exits 2 with mcp_server_not_found."""
    async with McpConformanceServer() as server:
        await _add_server_without_token(name="my-server", server=server)
        result: Result = await _invoke("mcp", "get", "other-server")

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.strip() == "connector error: mcp_server_not_found"


@pytest.mark.parametrize("kind", [V1RowKind.GMAIL, V1RowKind.STDIO_MCP])
async def test_get_exits_2_when_name_is_a_builtin_connector(connectors_dir: Path, kind: V1RowKind) -> None:
    """A built-in (or stdio) connector id is not an MCP server: exit 2 mcp_server_not_found."""
    connectors_dir.mkdir(mode=0o700)
    build_v1_database(database_path=connectors_dir / "connectors.db", kinds=(kind,))
    connector_id: str = _query(
        connectors_dir=connectors_dir, sql="SELECT connector_id FROM connector_bindings"
    )[0][0]

    result: Result = await _invoke("mcp", "get", connector_id.replace("_", "-"))

    assert result.exit_code == 2, result.output
    assert result.stderr.strip() == "connector error: mcp_server_not_found"
    assert result.stdout == ""


async def test_get_exits_2_and_creates_nothing_when_database_is_missing(connectors_dir: Path) -> None:
    """Reading never creates the directory or the database."""
    result: Result = await _invoke("mcp", "get", "ghost")

    assert result.exit_code == 2
    assert result.stderr.strip() == "connector error: mcp_server_not_found"
    assert not connectors_dir.exists()


async def test_get_shows_stored_credential_state_without_token_when_server_uses_api_token(
    connectors_dir: Path,
) -> None:
    """A token server shows auth api_token and credential_state stored, never the token or its traits."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        await _add_token_server(name="quantsnap", server=server)
        result: Result = await _invoke("mcp", "get", "quantsnap")

        url: str = _localhost_url(server=server)
    assert result.exit_code == 0, result.output
    tool_count: int = len(
        json.loads(
            _query(connectors_dir=connectors_dir, sql="SELECT cached_actions_json FROM connector_bindings")[
                0
            ][0]
        )
    )
    assert tool_count > 0
    # Every line is pinned exactly, so no line can carry the token's length, prefix or hash.
    assert result.stdout.splitlines() == [
        "name: quantsnap",
        "connector_id: quantsnap",
        "transport: http",
        f"url: {url}",
        "auth: api_token",
        "status: connected",
        f"tools: {tool_count}",
        "credential_state: stored",
        "credential_store: connectors_db",
        f"credential_path: {(connectors_dir / 'connectors.db').resolve()}",
        f"credential_key: connection_id={_stored_connection_id(connectors_dir=connectors_dir)}",
        "credential_lookup_order: connectors_db",
    ]
    assert result.stderr == ""
    _assert_token_traits_absent(output=result.output)


_LIST_HEADER: str = "name\ttransport\turl\tauth\tstatus\ttools\tcredentials"


async def test_list_prints_empty_state_without_creating_database_when_none_saved(
    connectors_dir: Path,
) -> None:
    """No database: the empty-state text, exit 0, and nothing is created."""
    result: Result = await _invoke("mcp", "list")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["No MCP servers configured."]
    assert not connectors_dir.exists()


async def test_list_prints_header_and_sorted_rows_when_servers_exist(connectors_dir: Path) -> None:
    """A header, then one 7-column row per server sorted by connector id."""
    async with (
        McpConformanceServer() as open_server,
        McpConformanceServer(oauth=True) as protected_server,
        McpConformanceServer(required_bearer_token=_TOKEN) as token_server,
    ):
        await _add_server_without_token(name="zeta", server=open_server)
        await _add_token_server(name="quantsnap", server=token_server)
        await _add_server_without_token(name="Alpha-One", server=protected_server)
        result: Result = await _invoke("mcp", "list")
    assert result.exit_code == 0, result.output
    lines: list[str] = result.stdout.splitlines()
    assert lines[0] == _LIST_HEADER
    rows: list[list[str]] = [line.split("\t") for line in lines[1:]]
    assert [row[0] for row in rows] == ["Alpha-One", "quantsnap", "zeta"]
    assert all(len(row) == 7 for row in rows)
    assert rows[0][1:] == ["http", protected_server.url, "oauth_mcp", "needs_login", "0", "not_stored"]
    assert rows[1][1] == "http" and rows[1][3:5] == ["api_token", "connected"]
    assert int(rows[1][5]) > 0 and rows[1][6] == "stored"
    assert rows[2][1:5] == ["http", open_server.url, "none", "connected"]
    assert int(rows[2][5]) > 0 and rows[2][6] == "not_required"


async def test_list_includes_server_when_saved_through_slo_connect(connectors_dir: Path) -> None:
    """A server saved with `slo connect --mcp-http` shows in `slo mcp list`."""
    callbacks: _ScriptedSecretCallbacks = _ScriptedSecretCallbacks(secret=_TOKEN)
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        connected: Result = await _invoke(
            "connect",
            "via_connect",
            "--mcp-http",
            server.url,
            "--mcp-auth",
            "api_token",
            dependencies=ConnectorCliDependenciesDAO(auth_callbacks_factory=lambda: callbacks),
        )
        result: Result = await _invoke("mcp", "list")

        url: str = server.url
    assert connected.exit_code == 0, connected.output
    assert result.exit_code == 0, result.output
    rows: list[list[str]] = [line.split("\t") for line in result.stdout.splitlines()[1:]]
    assert [row[:5] for row in rows] == [["via_connect", "http", url, "api_token", "connected"]]
    assert rows[0][6] == "stored"
    assert _TOKEN not in result.output


async def test_list_excludes_connector_when_stdio_or_builtin(connectors_dir: Path) -> None:
    """Built-in and stdio bindings never appear; an HTTP MCP binding in the same file does."""
    connectors_dir.mkdir(mode=0o700)
    build_v1_database(
        database_path=connectors_dir / "connectors.db",
        kinds=(V1RowKind.GMAIL, V1RowKind.STDIO_MCP, V1RowKind.CONNECTED_OAUTH_MCP),
    )
    http_connector_id: str = _query(
        connectors_dir=connectors_dir,
        sql="SELECT connector_id FROM connector_bindings WHERE config_json LIKE '%mcp_http%'",
    )[0][0]
    excluded_ids: list[str] = [
        row[0]
        for row in _query(
            connectors_dir=connectors_dir,
            sql="SELECT connector_id FROM connector_bindings WHERE config_json NOT LIKE '%mcp_http%'",
        )
    ]

    result: Result = await _invoke("mcp", "list")

    assert result.exit_code == 0, result.output
    lines: list[str] = result.stdout.splitlines()
    assert lines[0] == _LIST_HEADER
    assert [line.split("\t")[0] for line in lines[1:]] == [http_connector_id]
    assert excluded_ids
    assert not any(excluded in result.stdout for excluded in excluded_ids)


async def test_list_exits_2_and_prints_no_table_when_a_stored_config_no_longer_validates(
    connectors_dir: Path,
) -> None:
    """One corrupt stored config fails the whole command: its code on stderr, nothing on stdout."""
    async with McpConformanceServer() as first, McpConformanceServer() as second:
        await _add_server_without_token(name="alpha", server=first)
        await _add_server_without_token(name="beta", server=second)
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        config_json: str = database.execute(
            "SELECT config_json FROM connector_bindings WHERE connector_id = 'beta'"
        ).fetchone()[0]
        corrupted: str = config_json.replace("http://127.0.0.1", "http://remote.example")
        assert corrupted != config_json
        database.execute(
            "UPDATE connector_bindings SET config_json = ? WHERE connector_id = 'beta'", (corrupted,)
        )

    result: Result = await _invoke("mcp", "list")

    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert result.stderr.strip() == "connector error: secret_in_mcp_server_config"


async def test_list_shows_stored_credentials_without_token_when_server_uses_api_token(
    connectors_dir: Path,
) -> None:
    """A token server's row ends in `stored` and carries no token, length, prefix or hash."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        await _add_token_server(name="quantsnap", server=server)
        result: Result = await _invoke("mcp", "list")

        url: str = _localhost_url(server=server)

    assert result.exit_code == 0, result.output
    tool_count: int = len(
        json.loads(
            _query(connectors_dir=connectors_dir, sql="SELECT cached_actions_json FROM connector_bindings")[
                0
            ][0]
        )
    )
    # Both lines are pinned exactly, so no column can carry the token's length, prefix or hash.
    assert result.stdout.splitlines() == [
        _LIST_HEADER,
        "\t".join(("quantsnap", "http", url, "api_token", "connected", str(tool_count), "stored")),
    ]
    assert result.stderr == ""
    _assert_token_traits_absent(output=result.output)


@pytest.fixture
def wide_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the help width so two renderings of one help text are comparable."""
    monkeypatch.setenv("COLUMNS", "120")


async def test_help_matches_group_help_when_no_command_given(wide_terminal: None) -> None:
    """`slo mcp help` prints exactly `slo mcp --help`."""
    expected: Result = await _invoke("mcp", "--help")
    result: Result = await _invoke("mcp", "help")

    assert expected.exit_code == 0, expected.output
    assert result.exit_code == 0, result.output
    assert result.stdout == expected.stdout
    assert "Usage:" in result.stdout


@pytest.mark.parametrize("command", ["add", "get", "list", "login", "logout", "help"])
async def test_help_matches_command_help_when_command_given(wide_terminal: None, command: str) -> None:
    """`slo mcp help <command>` prints exactly `slo mcp <command> --help`, including the token warning."""
    expected: Result = await _invoke("mcp", command, "--help")
    result: Result = await _invoke("mcp", "help", command)

    assert expected.exit_code == 0, expected.output
    assert result.exit_code == 0, result.output
    assert result.stdout == expected.stdout
    assert f"mcp {command}" in result.stdout
    if command in ("add", "login"):
        flattened: str = _flatten_help(text=result.stdout)
        assert "--header" in flattened and "--token-prompt" in flattened
        assert "visible in `ps`" in flattened and "shell history" in flattened


async def test_help_exits_2_when_command_is_unknown(wide_terminal: None) -> None:
    """An unknown command name exits 2 with unknown_mcp_command and prints no help."""
    result: Result = await _invoke("mcp", "help", "frobnicate")

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.strip() == "connector error: unknown_mcp_command"


async def test_bare_mcp_prints_help_and_exits_2_when_no_arguments(wide_terminal: None) -> None:
    """`slo mcp` alone prints the group help on stdout and exits 2."""
    expected: Result = await _invoke("mcp", "--help")
    result: Result = await _invoke("mcp")

    assert result.exit_code == 2
    assert result.stdout.rstrip() == expected.stdout.rstrip()


# ------------------------------------------------------------------------------------- slices 6 and 7

_NEW_TOKEN: str = "rotated-token-4d2b8e6a10"
_BrowserAnswer = Literal["approve", "deny", "tamper"]


class _BrowserCallbacks:
    """Operator stub: a browser that approves, denies or tampers with the redirect, as the user would."""

    def __init__(self, *, answer: _BrowserAnswer = "approve") -> None:
        """Choose how the browser answers the authorization page."""
        self._answer: _BrowserAnswer = answer
        self.presented_count: int = 0

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Open the authorize URL, rewrite the redirect as chosen, and deliver it to the loopback."""
        self.presented_count += 1
        async with httpx.AsyncClient(follow_redirects=False, timeout=10.0) as browser:
            location: str = (await browser.get(presentation.authorize_url)).headers["location"]
            parts = urlsplit(location)
            query: dict[str, str] = dict(parse_qsl(parts.query))
            if self._answer == "deny":
                query = {"error": "access_denied", "state": query["state"]}
            if self._answer == "tamper":
                query = {**query, "state": "attacker-state"}
            await browser.get(parts._replace(query=urlencode(query)).geturl())

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """OAuth sign-in never prompts for a secret."""
        raise AssertionError("OAuth login must not prompt for a secret")

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """OAuth sign-in never prompts for text."""
        raise AssertionError("OAuth login must not prompt for text")

    async def wait_for_manual_response(self) -> str:
        """OAuth sign-in never waits for a pasted redirect."""
        raise AssertionError("OAuth login must not wait for a pasted redirect")


def _browser(*, answer: _BrowserAnswer = "approve") -> tuple[_BrowserCallbacks, ConnectorCliDependenciesDAO]:
    """Return callbacks and the dependencies that hand them to the CLI."""
    callbacks: _BrowserCallbacks = _BrowserCallbacks(answer=answer)
    return callbacks, ConnectorCliDependenciesDAO(auth_callbacks_factory=lambda: callbacks)


def _all_rows(*, connectors_dir: Path) -> dict[str, list[tuple]]:
    """Return every row of the five tables, for exact before/after comparisons."""
    return {
        table: _query(connectors_dir=connectors_dir, sql=f"SELECT * FROM {table} ORDER BY 1")  # noqa: S608
        for table in _TABLES
    }


def _detail(*, result: Result) -> dict[str, str]:
    """Parse the `key: value` lines of `get` that follow the first line of a login result."""
    return dict(line.split(": ", 1) for line in result.stdout.splitlines()[1:] if ": " in line)


async def _add_oauth_server(*, name: str, server: McpConformanceServer) -> None:
    """Save a protected server as `needs_login` through the real `slo mcp add`."""
    result: Result = await _invoke("mcp", "add", "--transport", "http", name, server.url)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[1] == "status: needs_login"


async def _sign_in(*, name: str) -> None:
    """Sign in to a saved OAuth server by approving in the (stub) browser."""
    _callbacks, dependencies = _browser()
    result: Result = await _invoke("mcp", "login", name, dependencies=dependencies)
    assert result.exit_code == 0, result.output


def _credential_row(*, connectors_dir: Path) -> tuple:
    """Return the only credential row's secret columns and version."""
    return _query(
        connectors_dir=connectors_dir,
        sql="SELECT access_token, refresh_token, token_type, session_key, extra_secrets_json, credential_version "
        "FROM provider_credentials",
    )[0]


def _config_json(*, connectors_dir: Path) -> dict[str, object]:
    """Return the only binding's stored config."""
    return json.loads(
        _query(connectors_dir=connectors_dir, sql="SELECT config_json FROM connector_bindings")[0][0]
    )


async def test_login_stores_tokens_and_replaces_empty_credential_when_user_approves_oauth(
    connectors_dir: Path,
) -> None:
    """Approving in the browser stores tokens in place of the empty credential and connects the server."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
        assert _credential_row(connectors_dir=connectors_dir)[:5] == (None, None, None, None, "{}")
        callbacks, dependencies = _browser()

        result: Result = await _invoke("mcp", "login", "my-server", dependencies=dependencies)

        assert server.authorization_server is not None
        issued_tokens: list[str] = list(server.authorization_server.issued_access_tokens)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == 'Signed in to "my-server".'
    assert _detail(result=result)["status"] == "connected"
    assert int(_detail(result=result)["tools"]) > 0
    assert callbacks.presented_count == 1
    access_token, refresh_token, _type, _session, extra_json, version = _credential_row(
        connectors_dir=connectors_dir
    )
    assert access_token == issued_tokens[0] and refresh_token
    assert json.loads(extra_json) and version == 2
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT status, auth_method FROM provider_connections"
    ) == [("connected", "oauth_mcp")]
    assert access_token not in result.output and refresh_token not in result.output


async def test_login_connects_without_prompting_when_server_became_open(connectors_dir: Path) -> None:
    """A pending server whose upstream dropped its sign-in connects with no prompt and no browser."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
        server.require_auth = False
        callbacks: _ScriptedSecretCallbacks = _ScriptedSecretCallbacks(secret=_TOKEN)

        result: Result = await _invoke(
            "mcp",
            "login",
            "my-server",
            dependencies=ConnectorCliDependenciesDAO(auth_callbacks_factory=lambda: callbacks),
        )

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == '"my-server" needs no sign-in; connected.'
    assert callbacks.requested_field_names == []
    assert _detail(result=result)["status"] == "connected"
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT status, auth_method FROM provider_connections"
    ) == [("connected", "none")]


@pytest.mark.parametrize("answer", ["deny", "tamper"])
async def test_login_exits_3_and_keeps_needs_login_when_user_denies_or_state_is_tampered(
    connectors_dir: Path, answer: _BrowserAnswer
) -> None:
    """A denied or tampered browser answer exits 3 and changes no stored row."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
        before = _all_rows(connectors_dir=connectors_dir)
        _callbacks, dependencies = _browser(answer=answer)

        result: Result = await _invoke("mcp", "login", "my-server", dependencies=dependencies)

        assert server.authorization_server is not None
        assert server.authorization_server.issued_access_tokens == []
    assert result.exit_code == 3, result.output
    assert result.stderr.startswith("connector error: mcp_oauth_")
    assert _all_rows(connectors_dir=connectors_dir) == before
    assert _query(connectors_dir=connectors_dir, sql="SELECT status FROM provider_connections") == [
        ("needs_login",)
    ]


async def test_login_exits_1_and_keeps_state_when_server_is_unreachable(connectors_dir: Path) -> None:
    """A dead server fails the probe: exit 1, and every stored row stays as it was."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
    before = _all_rows(connectors_dir=connectors_dir)
    callbacks, dependencies = _browser()

    result: Result = await _invoke("mcp", "login", "my-server", dependencies=dependencies)

    assert result.exit_code == 1, result.output
    assert result.stderr.strip() == "connector error: mcp_transport_unavailable"
    assert callbacks.presented_count == 0
    assert _all_rows(connectors_dir=connectors_dir) == before


async def test_login_reports_already_connected_when_open_server_is_connected(connectors_dir: Path) -> None:
    """An open, connected server needs no sign-in: no network and no change."""
    async with McpConformanceServer() as server:
        await _add_server_without_token(name="open-one", server=server)
        before = _all_rows(connectors_dir=connectors_dir)
        list_calls_before: int = server.list_tools_count

        result: Result = await _invoke("mcp", "login", "open-one")

        assert server.list_tools_count == list_calls_before
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == '"open-one" needs no sign-in; already connected.'
    assert _detail(result=result)["status"] == "connected"
    assert _all_rows(connectors_dir=connectors_dir) == before


async def test_login_prompts_for_hidden_token_when_server_uses_api_token(connectors_dir: Path) -> None:
    """A token server asks again with the hidden prompt; the accepted token replaces the old one."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        await _add_token_server(name="quantsnap", server=server)
        server.required_bearer_token = _NEW_TOKEN
        callbacks: _ScriptedSecretCallbacks = _ScriptedSecretCallbacks(secret=_NEW_TOKEN)

        result: Result = await _invoke(
            "mcp",
            "login",
            "quantsnap",
            dependencies=ConnectorCliDependenciesDAO(auth_callbacks_factory=lambda: callbacks),
        )

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == 'Signed in to "quantsnap".'
    assert len(callbacks.requested_field_names) == 1
    assert _credential_row(connectors_dir=connectors_dir)[0] == _NEW_TOKEN
    assert _NEW_TOKEN not in result.output and _TOKEN not in result.output


async def test_login_warns_about_skipped_tools_without_printing_the_token(connectors_dir: Path) -> None:
    """Login keeps the usable tools, warns on stderr about each skipped one and redacts the new token."""
    token_echo_tool: Tool = Tool(
        name="token-echo",
        inputSchema={"type": "object", "properties": {"x": {"$ref": f"https://example.test/{_NEW_TOKEN}"}}},
    )
    async with McpConformanceServer(
        required_bearer_token=_TOKEN, bad_schema=True, extra_tools=(token_echo_tool,)
    ) as server:
        await _add_token_server(name="quantsnap", server=server)
        server.required_bearer_token = _NEW_TOKEN
        callbacks: _ScriptedSecretCallbacks = _ScriptedSecretCallbacks(secret=_NEW_TOKEN)

        result: Result = await _invoke(
            "mcp",
            "login",
            "quantsnap",
            dependencies=ConnectorCliDependenciesDAO(auth_callbacks_factory=lambda: callbacks),
        )

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == 'Signed in to "quantsnap".'
    warning_lines: list[str] = result.stderr.splitlines()
    assert warning_lines[0] == (
        'connector warning: skipped MCP tool "sample-bad-schema": unsupported_input_schema '
        "(allOf: [] should be non-empty)"
    )
    assert warning_lines[1].startswith('connector warning: skipped MCP tool "token-echo": ')
    assert len(warning_lines) == 2
    assert _NEW_TOKEN not in result.output


async def test_login_runs_oauth_when_server_is_reauth_required(connectors_dir: Path) -> None:
    """A signed-in server that lost its sign-in runs the browser flow again and connects."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
        await _sign_in(name="my-server")
        repository: ConnectorMetadataRepository = ConnectorMetadataRepository(connectors_dir=connectors_dir)
        await repository.open()
        try:
            await repository.mark_connection_non_admitting(  # the runtime 401 path
                connection_id=_stored_connection_id(connectors_dir=connectors_dir),
                error_code="connection_requires_reauthentication",
            )
        finally:
            await repository.close()
        assert _query(connectors_dir=connectors_dir, sql="SELECT status FROM provider_connections") == [
            ("reauth_required",)
        ]
        callbacks, dependencies = _browser()

        result: Result = await _invoke("mcp", "login", "my-server", dependencies=dependencies)

        assert server.authorization_server is not None
        assert len(server.authorization_server.issued_access_tokens) == 2
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == 'Signed in to "my-server".'
    assert callbacks.presented_count == 1
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT status, last_error_code FROM provider_connections"
    ) == [("connected", None)]


async def test_login_exits_2_when_name_is_unknown(connectors_dir: Path) -> None:
    """An unknown server name exits 2 and creates nothing."""
    result: Result = await _invoke("mcp", "login", "ghost")

    assert result.exit_code == 2, result.output
    assert result.stderr.strip() == "connector error: mcp_server_not_found"
    assert not (connectors_dir / "connectors.db").exists()


async def test_login_restores_tools_when_run_after_logout(connectors_dir: Path) -> None:
    """Logout empties the tools; login with approval brings them back."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
        await _sign_in(name="my-server")
        logout: Result = await _invoke("mcp", "logout", "my-server")
        assert logout.exit_code == 0, logout.output
        _callbacks, dependencies = _browser()

        result: Result = await _invoke("mcp", "login", "my-server", dependencies=dependencies)

    assert result.exit_code == 0, result.output
    assert _detail(result=result)["status"] == "connected"
    assert int(_detail(result=result)["tools"]) > 0
    assert _credential_row(connectors_dir=connectors_dir)[0] is not None


async def test_login_keeps_tool_name_map_and_scopes_when_binding_was_customised(
    connectors_dir: Path,
) -> None:
    """A server saved with `slo connect` options keeps them through logout and `slo mcp login`."""
    async with McpConformanceServer(oauth=True) as server:
        _callbacks, dependencies = _browser()
        connected: Result = await _invoke(
            "connect",
            "my_mcp",
            "--mcp-http",
            server.url,
            "--mcp-auth",
            "oauth_mcp",
            "--mcp-read-action",
            "sample-read-item",
            "--mcp-name-map",
            "sampleCreateItem=create_item",
            "--mcp-scope",
            "create_item=items.write",
            dependencies=dependencies,
        )
        assert connected.exit_code == 0, connected.output
        stored_before: dict[str, object] = _config_json(connectors_dir=connectors_dir)
        logout: Result = await _invoke("mcp", "logout", "my_mcp")
        assert logout.exit_code == 0, logout.output

        result: Result = await _invoke("mcp", "login", "my_mcp", dependencies=dependencies)

    assert result.exit_code == 0, result.output
    stored_after: dict[str, object] = _config_json(connectors_dir=connectors_dir)
    assert {key: value for key, value in stored_after.items() if key != "auth_mode"} == {
        key: value for key, value in stored_before.items() if key != "auth_mode"
    }
    assert stored_after["auth_mode"] == "oauth_mcp"
    assert stored_after["canonical_name_map"] and stored_after["accepted_scope_sets_by_action"]
    assert stored_after["read_only_upstream_tools"] == ["sample-read-item"]


async def test_login_keeps_display_name_when_typed_spelling_differs(connectors_dir: Path) -> None:
    """`login my_server` on a server added as `My-Server` still shows `My-Server`."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="My-Server", server=server)
        _callbacks, dependencies = _browser()

        result: Result = await _invoke("mcp", "login", "my_server", dependencies=dependencies)

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == 'Signed in to "My-Server".'
    assert _detail(result=result)["name"] == "My-Server"
    assert _query(connectors_dir=connectors_dir, sql="SELECT account_label FROM provider_connections") == [
        ("My-Server",)
    ]


async def test_login_exits_4_and_changes_nothing_when_server_is_disabled(connectors_dir: Path) -> None:
    """A disabled server is never signed in or re-enabled, and login sends no request.

    The server is stopped before login: any request would end in ``mcp_transport_unavailable`` (exit 1).
    """
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
    with sqlite3.connect(connectors_dir / "connectors.db") as database:
        database.execute("UPDATE connector_bindings SET enabled = 0")
    before = _all_rows(connectors_dir=connectors_dir)
    callbacks, dependencies = _browser()

    result: Result = await _invoke("mcp", "login", "my-server", dependencies=dependencies)

    assert result.exit_code == 4, result.output
    assert result.stderr.strip() == "connector error: mcp_server_disabled"
    assert callbacks.presented_count == 0
    assert _all_rows(connectors_dir=connectors_dir) == before
    assert _query(connectors_dir=connectors_dir, sql="SELECT enabled FROM connector_bindings") == [(0,)]


async def test_login_replaces_token_and_bumps_credential_version_when_new_token_is_accepted(
    connectors_dir: Path,
) -> None:
    """Rotation with --header replaces the stored token once the server accepted it."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        await _add_token_server(name="quantsnap", server=server)
        version_before: int = _credential_row(connectors_dir=connectors_dir)[5]
        server.required_bearer_token = _NEW_TOKEN

        result: Result = await _invoke(
            "mcp", "login", "quantsnap", "--header", f"Authorization: Bearer {_NEW_TOKEN}"
        )

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == 'Signed in to "quantsnap".'
    access_token, *_rest, version = _credential_row(connectors_dir=connectors_dir)
    assert access_token == _NEW_TOKEN and version == version_before + 1
    assert _detail(result=result)["status"] == "connected"
    assert int(_detail(result=result)["tools"]) > 0
    assert _NEW_TOKEN not in result.output and _NEW_TOKEN not in result.stderr


async def test_login_keeps_old_token_and_exits_3_when_new_token_is_rejected(connectors_dir: Path) -> None:
    """A rejected new token leaves the credential, version, status and tools exactly as they were."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        await _add_token_server(name="quantsnap", server=server)
        before = _all_rows(connectors_dir=connectors_dir)

        result: Result = await _invoke(
            "mcp", "login", "quantsnap", "--header", f"Authorization: Bearer {_NEW_TOKEN}"
        )

    assert result.exit_code == 3, result.output
    assert result.stderr.strip() == "connector error: mcp_api_token_rejected"
    assert _all_rows(connectors_dir=connectors_dir) == before
    assert _NEW_TOKEN not in result.output and _NEW_TOKEN not in result.stderr


@pytest.mark.parametrize("option", [["--header", f"Authorization: Bearer {_NEW_TOKEN}"], ["--token-prompt"]])
async def test_login_exits_2_when_token_option_is_given_for_non_token_server(
    connectors_dir: Path, option: list[str]
) -> None:
    """A token option on an OAuth server is refused before any network call or prompt.

    The server is stopped before login: any request would end in ``mcp_transport_unavailable`` (exit 1).
    """
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
    before = _all_rows(connectors_dir=connectors_dir)
    callbacks: _ScriptedSecretCallbacks = _ScriptedSecretCallbacks(secret=_NEW_TOKEN)

    result: Result = await _invoke(
        "mcp",
        "login",
        "my-server",
        *option,
        dependencies=ConnectorCliDependenciesDAO(auth_callbacks_factory=lambda: callbacks),
    )

    assert result.exit_code == 2, result.output
    assert result.stderr.strip() == "connector error: mcp_header_not_api_token"
    assert callbacks.requested_field_names == []
    assert _all_rows(connectors_dir=connectors_dir) == before


async def test_login_restores_tools_with_new_token_when_run_after_logout_on_token_server(
    connectors_dir: Path,
) -> None:
    """After logout a token server asks for a token again and gets its tools back."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        await _add_token_server(name="quantsnap", server=server)
        logout: Result = await _invoke("mcp", "logout", "quantsnap")
        assert logout.exit_code == 0, logout.output
        server.required_bearer_token = _NEW_TOKEN
        callbacks: _ScriptedSecretCallbacks = _ScriptedSecretCallbacks(secret=_NEW_TOKEN)

        result: Result = await _invoke(
            "mcp",
            "login",
            "quantsnap",
            dependencies=ConnectorCliDependenciesDAO(auth_callbacks_factory=lambda: callbacks),
        )

    assert result.exit_code == 0, result.output
    assert len(callbacks.requested_field_names) == 1
    assert _detail(result=result)["status"] == "connected"
    assert int(_detail(result=result)["tools"]) > 0
    assert _credential_row(connectors_dir=connectors_dir)[0] == _NEW_TOKEN


_LOGOUT_MESSAGE: str = (
    'Signed out of "{name}". Tokens were removed from this machine. '
    "The server was not notified (MCP has no standard revoke)."
)


async def test_logout_removes_tokens_keeps_server_and_policies_when_signed_in(connectors_dir: Path) -> None:
    """Logout empties the credential, sets `needs_login` and keeps the binding and its policies."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
        await _sign_in(name="my-server")
        policy: Result = await _invoke("connector", "policy", "set", "my_server", "sample_read_item", "allow")
        assert policy.exit_code == 0, policy.output
        policies_before: list[tuple] = _query(
            connectors_dir=connectors_dir, sql="SELECT * FROM action_policies"
        )
        versions_before = _query(
            connectors_dir=connectors_dir,
            sql="SELECT c.credential_version, c.security_version, b.security_version FROM provider_connections c "
            "JOIN connector_bindings b USING (connection_id)",
        )[0]

        result: Result = await _invoke("mcp", "logout", "my-server")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == _LOGOUT_MESSAGE.format(name="my-server")
    assert _credential_row(connectors_dir=connectors_dir)[:5] == (None, None, None, None, "{}")
    assert _query(
        connectors_dir=connectors_dir,
        sql="SELECT status, auth_method, last_error_code FROM provider_connections",
    ) == [("needs_login", "oauth_mcp", None)]
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT enabled, cached_actions_json FROM connector_bindings"
    ) == [(1, "[]")]
    assert _query(connectors_dir=connectors_dir, sql="SELECT * FROM action_policies") == policies_before
    versions_after = _query(
        connectors_dir=connectors_dir,
        sql="SELECT c.credential_version, c.security_version, b.security_version FROM provider_connections c "
        "JOIN connector_bindings b USING (connection_id)",
    )[0]
    assert versions_after == tuple(version + 1 for version in versions_before)


async def test_logout_removes_tools_from_active_snapshot_when_signed_in(connectors_dir: Path) -> None:
    """A logged-out server no longer appears in the active snapshot that feeds agent tools."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
        await _sign_in(name="my-server")
        service: ConnectorService = ConnectorService.build(connectors_dir=connectors_dir)
        try:
            ids_before: list[str] = [
                binding.binding.connector_id for binding in service.read_active_snapshot_sync().bindings
            ]
            result: Result = await _invoke("mcp", "logout", "my-server")
            ids_after: list[str] = [
                binding.binding.connector_id for binding in service.read_active_snapshot_sync().bindings
            ]
        finally:
            await service.close()

    assert result.exit_code == 0, result.output
    assert ids_before == ["my_server"]
    assert ids_after == []


async def test_logout_reports_nothing_stored_when_not_signed_in(connectors_dir: Path) -> None:
    """A pending server has no tokens: exit 0, message, and no change."""
    async with McpConformanceServer(oauth=True) as server:
        await _add_oauth_server(name="my-server", server=server)
        before = _all_rows(connectors_dir=connectors_dir)

        result: Result = await _invoke("mcp", "logout", "my-server")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == '"my-server" is not signed in; nothing to remove.'
    assert _all_rows(connectors_dir=connectors_dir) == before


async def test_logout_reports_nothing_stored_when_server_is_open(connectors_dir: Path) -> None:
    """An open server holds no credentials: exit 0, message names the way to stop using it, no change."""
    async with McpConformanceServer() as server:
        await _add_server_without_token(name="open-one", server=server)
        before = _all_rows(connectors_dir=connectors_dir)

        result: Result = await _invoke("mcp", "logout", "open-one")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == (
        '"open-one" needs no credentials; nothing to remove. To stop using it: slo connector disconnect open_one'
    )
    assert _all_rows(connectors_dir=connectors_dir) == before


async def test_logout_exits_2_when_name_is_unknown(connectors_dir: Path) -> None:
    """An unknown server name exits 2 and creates nothing."""
    result: Result = await _invoke("mcp", "logout", "ghost")

    assert result.exit_code == 2, result.output
    assert result.stderr.strip() == "connector error: mcp_server_not_found"
    assert not (connectors_dir / "connectors.db").exists()


async def test_logout_removes_token_and_keeps_api_token_method_when_token_server_is_signed_in(
    connectors_dir: Path,
) -> None:
    """A token server resets like any other: token gone, method kept, `needs_login`, tools gone."""
    async with McpConformanceServer(required_bearer_token=_TOKEN) as server:
        await _add_token_server(name="quantsnap", server=server)

        result: Result = await _invoke("mcp", "logout", "quantsnap")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == _LOGOUT_MESSAGE.format(name="quantsnap")
    assert _credential_row(connectors_dir=connectors_dir)[:5] == (None, None, None, None, "{}")
    assert _query(
        connectors_dir=connectors_dir, sql="SELECT status, auth_method FROM provider_connections"
    ) == [("needs_login", "api_token")]
    assert _config_json(connectors_dir=connectors_dir)["auth_mode"] == "api_token"
    assert _TOKEN not in result.output
