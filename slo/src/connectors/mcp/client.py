"""Provider-agnostic MCP host with passive runtime auth and owned transport generations."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import unicodedata
from collections.abc import Awaitable
from contextlib import AsyncExitStack
from datetime import timedelta
from io import TextIOBase
from typing import Literal, Optional, TextIO, TypeVar, cast
from urllib.parse import parse_qsl, urlparse

import httpx
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from mcp.types import CallToolResult, ListToolsResult, Tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.connectors.dao import (
    ConnectorActionClass,
    ConnectorActionResultDAO,
    ConnectorActionSpecDAO,
    canonical_json_bytes,
)
from src.connectors.errors import (
    ConnectorConfigError,
    ConnectorError,
    ConnectorReauthRequiredError,
    ConnectorScopeError,
    ConnectorSecurityError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
    ConnectorUncertainWriteError,
)
from src.connectors.mcp.tool_schema_policy import (
    McpSkippedToolDAO,
    McpToolSchemaPolicy,
    UnsupportedToolInputSchemaError,
)
from src.connectors.redactor import SecretRedactor

_LOGGER: logging.Logger = logging.getLogger(__name__)
_RequestResultT = TypeVar("_RequestResultT")
_INSUFFICIENT_SCOPE_RE: re.Pattern[str] = re.compile(r'(?:^|[ ,])error="insufficient_scope"(?:[, ]|$)')
_FORBIDDEN_MCP_SECRET_FLAGS: frozenset[str] = frozenset(
    {"--token", "--api-key", "--api_key", "--password", "--secret", "--authorization", "--bearer"}
)
_FORBIDDEN_MCP_QUERY_KEYS: frozenset[str] = frozenset(
    {"token", "access_token", "refresh_token", "api_key", "key", "secret", "password", "auth"}
)
_MCP_ACTION_ID_RE: re.Pattern[str] = re.compile(r"[^a-z0-9_]+")
_MCP_ACTION_UNDERSCORES_RE: re.Pattern[str] = re.compile(r"_+")
_MAX_MCP_PAGES: int = 50
_MAX_MCP_TOOLS: int = 500
_MAX_MCP_STDERR_BYTES: int = 16 * 1024
_MAX_MCP_RESULT_BYTES: int = 1024 * 1024
_DEFAULT_MCP_TIMEOUT_SECONDS: float = 30.0


class McpServerConfigDAO(BaseModel):
    """Persist non-secret process or resource settings for one MCP server."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transport_mode: Literal["mcp_stdio", "mcp_http"] = Field(description="MCP transport used by the server.")
    command: Optional[str] = Field(default=None, description="Explicit stdio executable, absent for HTTP.")
    args: tuple[str, ...] = Field(default=(), description="Secret-free stdio arguments, in command order.")
    cwd: Optional[str] = Field(default=None, description="Optional stdio working directory.")
    url: Optional[str] = Field(default=None, description="HTTPS MCP resource URL or loopback HTTP test URL.")
    timeout_seconds: float = Field(
        default=_DEFAULT_MCP_TIMEOUT_SECONDS, gt=0.0, description="MCP operation timeout in seconds."
    )
    sse_read_timeout_seconds: float = Field(
        default=300.0, gt=0.0, description="Maximum server event-stream read wait in seconds."
    )
    terminate_on_close: bool = Field(
        default=True, description="Terminate an HTTP MCP server session when its client generation closes."
    )
    oauth_redirect_port: int = Field(
        default=8765,
        ge=0,
        le=65535,
        description="Loopback OAuth callback port; zero requests an ephemeral port.",
    )
    oauth_client_name: str = Field(
        default="Slo", description="Name advertised during OAuth client registration."
    )

    @model_validator(mode="after")
    def _validate_transport_and_secret_hygiene(self) -> "McpServerConfigDAO":
        """Reject incomplete transport configuration and any persisted credential-bearing values."""
        try:
            if self.transport_mode == "mcp_stdio":
                if not self.command or self.url is not None:
                    raise ValueError("mcp_stdio requires command and forbids url")
                self._ensure_safe_arguments()
                return self
            if not self.url or self.command is not None or self.args or self.cwd is not None:
                raise ValueError("mcp_http requires url and forbids stdio settings")
            self._ensure_safe_http_url()
            return self
        except ConnectorSecurityError:
            raise
        except ValueError as error:
            if str(error).startswith(("mcp_stdio requires", "mcp_http requires")):
                raise
            raise ConnectorSecurityError("secret_in_mcp_server_config") from None
        except TypeError:
            raise ConnectorSecurityError("secret_in_mcp_server_config") from None

    def _ensure_safe_arguments(self) -> None:
        """Reject secret-named flags without echoing their potentially sensitive values."""
        for argument in self.args:
            flag_name: str = argument.lower().split("=", maxsplit=1)[0]
            if flag_name in _FORBIDDEN_MCP_SECRET_FLAGS or any(
                secret_word in flag_name for secret_word in ("secret", "password", "token")
            ):
                raise ConnectorSecurityError("secret_in_mcp_server_config")

    def _ensure_safe_http_url(self) -> None:
        """Require an HTTPS resource or loopback test endpoint without embedded credentials."""
        parsed_url = urlparse(self.url or "")
        is_local_http: bool = parsed_url.scheme == "http" and parsed_url.hostname in {
            "127.0.0.1",
            "localhost",
            "::1",
        }
        if (
            (parsed_url.scheme != "https" and not is_local_http)
            or parsed_url.username is not None
            or parsed_url.password is not None
            or parsed_url.fragment
        ):
            raise ConnectorSecurityError("secret_in_mcp_server_config")
        for query_key, _query_value in parse_qsl(parsed_url.query, keep_blank_values=True):
            if query_key.lower() in _FORBIDDEN_MCP_QUERY_KEYS:
                raise ConnectorSecurityError("secret_in_mcp_server_config")


class RedactedBoundedStderrPipe(TextIOBase):
    """Read a private subprocess pipe, redact diagnostics and retain only its 16 KiB tail."""

    def __init__(self, *, secret_redactor: SecretRedactor, max_bytes: int = _MAX_MCP_STDERR_BYTES) -> None:
        """Create pipe descriptors and a joined reader before starting the MCP child."""
        self._secret_redactor: SecretRedactor = secret_redactor
        self._max_bytes: int = max_bytes
        self._buffer: bytearray = bytearray()
        self._write_lock: threading.Lock = threading.Lock()
        self._reader_error: Optional[BaseException] = None
        self._read_descriptor, self._write_descriptor = os.pipe()
        self._reader_thread: threading.Thread = threading.Thread(
            target=self._read_child_stderr,
            name="mcp-stderr-redactor",
            daemon=True,
        )
        self._reader_thread.start()

    def fileno(self) -> int:
        """Return the private pipe's child-write descriptor to the MCP SDK subprocess launcher."""
        return self._write_descriptor

    def write(self, text: str) -> int:
        """Route a direct text write through the same redacting pipe reader; drop it once closed."""
        write_descriptor: int = self._write_descriptor
        if write_descriptor < 0:
            return len(text)
        try:
            return os.write(write_descriptor, text.encode("utf-8", errors="replace"))
        except OSError:
            return len(text)

    def flush(self) -> None:
        """Accept flush requests without forwarding diagnostics outside the redacted buffer."""
        return None

    def close(self) -> None:
        """Close the parent writer, join the reader and surface any owned reader failure."""
        with self._write_lock:
            if self._write_descriptor >= 0:
                os.close(self._write_descriptor)
                self._write_descriptor = -1
        self._reader_thread.join(timeout=5.0)
        if self._reader_thread.is_alive():
            raise ConnectorTransportError("mcp_stderr_reader_close_timeout")
        if self._reader_error is not None:
            raise ConnectorTransportError("mcp_stderr_reader_failed") from None

    @property
    def text(self) -> str:
        """Return retained redacted diagnostics as replacement-decoded UTF-8."""
        with self._write_lock:
            return bytes(self._buffer).decode("utf-8", errors="replace")

    def _read_child_stderr(self) -> None:
        """Drain child stderr, retaining a bounded overlap so secrets split across reads stay scrubbed."""
        pending_text: str = ""
        overlap_chars: int = 8192
        try:
            with os.fdopen(self._read_descriptor, "rb") as child_stderr_reader:
                while stderr_chunk := child_stderr_reader.read1(4096):
                    pending_text += stderr_chunk.decode("utf-8", errors="replace")
                    complete_lines: list[str] = pending_text.splitlines(keepends=True)
                    if complete_lines and complete_lines[-1].endswith(("\n", "\r")):
                        flush_text: str = pending_text
                        pending_text = ""
                    elif len(pending_text) > self._max_bytes + overlap_chars:
                        split_at: int = len(pending_text) - overlap_chars
                        flush_text = pending_text[:split_at]
                        pending_text = pending_text[split_at:]
                    else:
                        continue
                    redacted_text: str = self._secret_redactor.redact_text(text=flush_text)
                    self._retain_redacted_stderr(text=redacted_text)
                if pending_text:
                    self._retain_redacted_stderr(text=self._secret_redactor.redact_text(text=pending_text))
        except BaseException as error:
            self._reader_error = error

    def _retain_redacted_stderr(self, *, text: str) -> None:
        """Append only redacted bytes and discard older text past the diagnostics cap."""
        redacted_bytes: bytes = text.encode("utf-8", errors="replace")
        with self._write_lock:
            self._buffer.extend(redacted_bytes)
            overflow_bytes: int = len(self._buffer) - self._max_bytes
            if overflow_bytes > 0:
                del self._buffer[:overflow_bytes]


class McpHttpRejectionDAO(BaseModel):
    """Describe one HTTP status that made the MCP transport refuse a POST before any JSON-RPC reply."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status_code: int = Field(description="HTTP status returned for the rejected MCP POST.")
    is_insufficient_scope: bool = Field(
        description='Whether the WWW-Authenticate challenge carried error="insufficient_scope".'
    )

    @classmethod
    def from_response(cls, *, response: httpx.Response) -> "McpHttpRejectionDAO":
        """Read only the status and machine-readable scope challenge from a rejected response."""
        challenge: str = response.headers.get("www-authenticate", "")
        return cls(
            status_code=response.status_code,
            is_insufficient_scope=bool(_INSUFFICIENT_SCOPE_RE.search(challenge)),
        )

    def to_connector_error(self) -> ConnectorError:
        """Translate a pre-processing HTTP rejection into its typed, retry-free connector error."""
        if self.status_code == 401:
            return ConnectorReauthRequiredError("mcp_http_401")
        if self.status_code == 403 and self.is_insufficient_scope:
            return ConnectorScopeError("mcp_http_insufficient_scope")
        if self.status_code == 403:
            return ConnectorTransportError("mcp_http_forbidden")
        if self.status_code < 400:
            return ConnectorTransportError("mcp_http_redirect_refused")
        return ConnectorTransportError("mcp_http_rejected")

    @property
    def proves_request_not_processed(self) -> bool:
        """Report whether the status means the server refused the request rather than failing in it."""
        return self.status_code < 500


class _McpTransportEndedError(Exception):
    """Signal that a generation's transport stopped before an in-flight request received its reply."""

    def __init__(self, *, http_rejection: Optional[McpHttpRejectionDAO]) -> None:
        """Retain the recorded HTTP rejection, if the transport ended because of one."""
        super().__init__("mcp_transport_ended")
        self.http_rejection: Optional[McpHttpRejectionDAO] = http_rejection


class _McpTransportStartFailedError(Exception):
    """Signal from a generation owner task that its transport never became ready."""


async def _join_despite_cancellation(*, awaitables: tuple[Awaitable[object], ...]) -> None:
    """Wait for owned tasks to settle even if the joining caller is cancelled, then re-raise.

    Args:
        awaitables (tuple[Awaitable[object], ...]): Tasks whose settlement the caller owns.

    Raises:
        asyncio.CancelledError: The caller was cancelled; raised only after every task settled.
    """
    if not awaitables:
        return
    settlement: asyncio.Future[list[object]] = asyncio.ensure_future(
        asyncio.gather(*awaitables, return_exceptions=True)
    )
    try:
        await asyncio.shield(settlement)
    except asyncio.CancelledError:
        await settlement
        raise


class _McpTransportGeneration:
    """Own one credential generation's MCP session from its owner task through admitted callers.

    AnyIO transports must be entered and exited by the same task, so one owner task opens the
    transport, publishes the session, waits for retirement and closes it. Callers are admitted by
    task; a retired generation closes only after its last admitted caller leaves.
    """

    def __init__(
        self,
        *,
        version: int,
        config: McpServerConfigDAO,
        secret_redactor: SecretRedactor,
        access_token: Optional[str],
        auth: Optional[httpx.Auth],
    ) -> None:
        """Capture everything needed to open the transport later in its owner task."""
        self.version: int = version
        self._config: McpServerConfigDAO = config
        self._secret_redactor: SecretRedactor = secret_redactor
        self._access_token: Optional[str] = access_token
        self._auth: Optional[httpx.Auth] = auth
        self._close_event: asyncio.Event = asyncio.Event()
        self._owner_task: Optional[asyncio.Task[None]] = None
        self._session: Optional[ClientSession] = None
        self._active_tasks: set[asyncio.Task[object]] = set()
        self._retired: bool = False
        self._http_rejection: Optional[McpHttpRejectionDAO] = None
        self._cleanup_failure: Optional[BaseException] = None
        self._transport_failure: Optional[BaseException] = None
        self.stderr_pipe: Optional[RedactedBoundedStderrPipe] = None

    @property
    def is_reusable(self) -> bool:
        """Report whether new callers may borrow this live, unretired session."""
        return (
            not self._retired
            and self._session is not None
            and self._owner_task is not None
            and not self._owner_task.done()
        )

    @property
    def active_tasks(self) -> frozenset[asyncio.Task[object]]:
        """Return a snapshot of callers currently admitted to this generation."""
        return frozenset(self._active_tasks)

    @property
    def session(self) -> ClientSession:
        """Return the initialized session published by the owner task."""
        if self._session is None:
            raise ConnectorTransportError("mcp_transport_unavailable")
        return self._session

    async def start(self) -> None:
        """Open and initialize the transport in a dedicated owner task.

        Raises:
            ConnectorReauthRequiredError: The resource rejected the admitted token with HTTP 401.
            ConnectorScopeError: The resource returned 403 insufficient_scope.
            ConnectorTransportError: The server could not be started, reached or initialized.
            asyncio.CancelledError: Startup was cancelled; the owner task is joined first.
        """
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._owner_task = asyncio.create_task(self._own_transport(ready=ready))
        try:
            await asyncio.shield(ready)
        except _McpTransportStartFailedError:
            await _join_despite_cancellation(awaitables=(self._owner_task,))
            raise self._startup_error() from None
        except asyncio.CancelledError:
            self._close_event.set()
            self._owner_task.cancel()
            await _join_despite_cancellation(awaitables=(self._owner_task,))
            raise

    def admit(self, *, task: asyncio.Task[object]) -> None:
        """Register one caller while the client's generation lock is held."""
        self._active_tasks.add(task)

    def release(self, *, task: asyncio.Task[object]) -> None:
        """Remove one caller that no longer uses this session."""
        self._active_tasks.discard(task)

    def retire(self) -> None:
        """Stop admitting callers; the transport closes once no admitted caller remains."""
        self._retired = True

    @property
    def is_closable(self) -> bool:
        """Report whether the generation is retired and has no remaining callers."""
        return self._retired and not self._active_tasks

    async def run_request(self, *, request: Awaitable[_RequestResultT]) -> _RequestResultT:
        """Await one session request, failing fast if the transport ends before it replies.

        Args:
            request (Awaitable[_RequestResultT]): One MCP session request coroutine.

        Returns:
            _RequestResultT: The request's result.

        Raises:
            _McpTransportEndedError: The owner transport ended first, carrying any HTTP rejection.
            asyncio.CancelledError: The caller was cancelled; the request task is joined first.
        """
        request_task: asyncio.Future[_RequestResultT] = asyncio.ensure_future(request)
        owner_task: asyncio.Task[None] = self._require_owner_task()
        try:
            pending_futures: set[asyncio.Future[object]] = {
                cast(asyncio.Future[object], request_task),
                cast(asyncio.Future[object], owner_task),
            }
            await asyncio.wait(pending_futures, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            request_task.cancel()
            await _join_despite_cancellation(awaitables=(request_task,))
            raise
        if request_task.done():
            return request_task.result()
        request_task.cancel()
        await _join_despite_cancellation(awaitables=(request_task,))
        raise _McpTransportEndedError(http_rejection=self._http_rejection)

    async def close(self) -> Optional[BaseException]:
        """Signal the owner task to close the transport and wait for it, even under cancellation.

        Returns:
            Optional[BaseException]: An unexpected error raised by orderly cleanup, if any.
        """
        self._retired = True
        self._close_event.set()
        if self._owner_task is not None:
            await _join_despite_cancellation(awaitables=(self._owner_task,))
        return self._cleanup_failure

    def _require_owner_task(self) -> asyncio.Task[None]:
        """Return the owner task of a started generation."""
        if self._owner_task is None:
            raise ConnectorTransportError("mcp_transport_unavailable")
        return self._owner_task

    def _startup_error(self) -> ConnectorError:
        """Classify a failed transport start without exposing SDK exception groups.

        An HTTP refusal wins; otherwise a typed connector error raised by our own provisional OAuth
        callbacks (for example a rejected redirect) is surfaced instead of a generic transport error.
        """
        if self._http_rejection is not None:
            return self._http_rejection.to_connector_error()
        owned_error: Optional[ConnectorError] = self._find_connector_error(error=self._transport_failure)
        return owned_error or ConnectorTransportError("mcp_transport_unavailable")

    @staticmethod
    def _find_connector_error(*, error: Optional[BaseException]) -> Optional[ConnectorError]:
        """Search an exception tree (groups, causes, contexts) for a safe-coded connector error."""
        pending_errors: list[Optional[BaseException]] = [error]
        visited_error_ids: set[int] = set()
        while pending_errors:
            current_error: Optional[BaseException] = pending_errors.pop()
            if current_error is None or id(current_error) in visited_error_ids:
                continue
            visited_error_ids.add(id(current_error))
            if isinstance(current_error, ConnectorError):
                return current_error
            if isinstance(current_error, BaseExceptionGroup):
                pending_errors.extend(current_error.exceptions)
            pending_errors.extend((current_error.__cause__, current_error.__context__))
        return None

    async def _record_http_rejection(self, response: httpx.Response) -> None:
        """httpx response hook: keep a typed POST rejection that SDK task groups would discard."""
        if response.request.method != "POST" or response.status_code == 404:
            return
        if response.status_code < 300:
            self._http_rejection = None
            return
        self._http_rejection = McpHttpRejectionDAO.from_response(response=response)

    async def _own_transport(self, *, ready: asyncio.Future[None]) -> None:
        """Open, retain and close one transport entirely within this owner task.

        A transport that dies during use (for example an HTTP 401 inside the SDK task group) is
        already reported to in-flight callers by ``run_request``; only errors raised while closing a
        healthy transport are recorded as cleanup failures.
        """
        exit_stack: AsyncExitStack = AsyncExitStack()
        transport_failed: bool = False
        try:
            read_stream, write_stream = await self._enter_transport(exit_stack=exit_stack)
            client_session: ClientSession = await exit_stack.enter_async_context(
                ClientSession(
                    read_stream=read_stream,
                    write_stream=write_stream,
                    read_timeout_seconds=timedelta(seconds=self._config.timeout_seconds),
                )
            )
            await client_session.initialize()
            self._session = client_session
            ready.set_result(None)
            await self._close_event.wait()
        except BaseException:
            transport_failed = True
            if not ready.done():
                ready.set_exception(_McpTransportStartFailedError())
        finally:
            await self._close_transport(exit_stack=exit_stack, transport_failed=transport_failed)

    async def _enter_transport(
        self, *, exit_stack: AsyncExitStack
    ) -> tuple[MemoryObjectReceiveStream[SessionMessage | Exception], MemoryObjectSendStream[SessionMessage]]:
        """Enter the configured stdio or passive HTTP transport on the owner task's exit stack."""
        if self._config.transport_mode == "mcp_stdio":
            self.stderr_pipe = RedactedBoundedStderrPipe(secret_redactor=self._secret_redactor)
            return await exit_stack.enter_async_context(
                stdio_client(
                    server=StdioServerParameters(
                        command=self._config.command or "",
                        args=list(self._config.args),
                        cwd=self._config.cwd,
                    ),
                    errlog=cast(TextIO, self.stderr_pipe),
                )
            )
        headers: dict[str, str] = {}
        if self._access_token is not None:
            self._secret_redactor.register_secret(value=self._access_token)
            headers["Authorization"] = f"Bearer {self._access_token}"
        http_client: httpx.AsyncClient = await exit_stack.enter_async_context(
            httpx.AsyncClient(
                headers=headers,
                auth=self._auth,
                timeout=httpx.Timeout(
                    self._config.timeout_seconds, read=self._config.sse_read_timeout_seconds
                ),
                follow_redirects=False,
                event_hooks={"response": [self._record_http_rejection]},
            )
        )
        read_stream, write_stream, _session_id_callback = await exit_stack.enter_async_context(
            streamable_http_client(
                url=self._config.url or "",
                http_client=http_client,
                terminate_on_close=self._config.terminate_on_close,
            )
        )
        return read_stream, write_stream

    async def _close_transport(self, *, exit_stack: AsyncExitStack, transport_failed: bool) -> None:
        """Exit transport contexts and the stderr reader, recording only unexpected cleanup errors."""
        try:
            await exit_stack.aclose()
        except BaseException as error:
            if transport_failed:
                self._transport_failure = error
            else:
                self._cleanup_failure = error
        if self.stderr_pipe is None:
            return
        try:
            self.stderr_pipe.close()
        except ConnectorTransportError as error:
            self._cleanup_failure = self._cleanup_failure or error


class McpConnectorClient:
    """Own MCP transports, discovery limits, action-name mapping and passive runtime calls."""

    def __init__(self, *, config: McpServerConfigDAO, secret_redactor: SecretRedactor) -> None:
        """Capture validated server settings and one operation-owned redactor without I/O."""
        self._config: McpServerConfigDAO = config
        self._secret_redactor: SecretRedactor = secret_redactor
        self._generation_lock: asyncio.Lock = asyncio.Lock()
        self._close_lock: asyncio.Lock = asyncio.Lock()
        self._active_generation: Optional[_McpTransportGeneration] = None
        self._retired_generations: list[_McpTransportGeneration] = []
        self._cleanup_failures: list[BaseException] = []
        self._closed: bool = False
        self._stderr_pipe: Optional[RedactedBoundedStderrPipe] = None
        self._schema_policy: McpToolSchemaPolicy = McpToolSchemaPolicy()
        self._skipped_tools: tuple[McpSkippedToolDAO, ...] = ()

    @property
    def skipped_tools(self) -> tuple[McpSkippedToolDAO, ...]:
        """Return the tools the latest ``list_actions`` left out because their input schema is unusable."""
        return self._skipped_tools

    @property
    def stderr_text(self) -> str:
        """Return the most recently owned stdio generation's bounded redacted stderr."""
        if self._stderr_pipe is None:
            return ""
        return self._stderr_pipe.text

    @property
    def is_closed(self) -> bool:
        """Report whether the client has sealed all new generation acquisitions."""
        return self._closed

    async def list_actions(
        self,
        *,
        credential_version: int,
        access_token: Optional[str],
        canonical_name_map: dict[str, str],
        read_only_upstream_tools: tuple[str, ...],
        accepted_scope_sets_by_action: Optional[dict[str, tuple[tuple[str, ...], ...]]] = None,
        auth: Optional[httpx.Auth] = None,
    ) -> tuple[ConnectorActionSpecDAO, ...]:
        """Discover bounded paginated tool declarations and normalize their safe action specs.

        A tool whose input schema the MCP schema policy rejects is skipped, logged as a warning and
        recorded in ``skipped_tools``; the other tools are still returned.

        Args:
            credential_version (int): Admitted SQLite credential generation for this transport.
            access_token (Optional[str]): Already-admitted bearer token, never refreshed here.
            canonical_name_map (dict[str, str]): Explicit upstream-to-canonical action IDs.
            read_only_upstream_tools (tuple[str, ...]): Exact upstream names approved as READ.
            accepted_scope_sets_by_action (Optional[dict[str, tuple[tuple[str, ...], ...]]]): Explicit
                alternative scope grants by canonical action ID. Defaults to None.
            auth (Optional[httpx.Auth]): Provisional SDK OAuth provider, only during authentication.
                Defaults to None.

        Returns:
            tuple[ConnectorActionSpecDAO, ...]: Sanitized, canonical declarations of the accepted tools.

        Raises:
            ConnectorConfigError: The server returns invalid, oversized or colliding tool metadata.
            ConnectorReauthRequiredError: The resource rejects the admitted token with HTTP 401.
            ConnectorStaleAuthorizationError: A caller attempts to use an older credential generation.
            ConnectorTransportError: The MCP peer fails during discovery.
        """
        current_task: asyncio.Task[object] = self._require_current_task()
        generation: _McpTransportGeneration = await self._admit_caller(
            credential_version=credential_version, access_token=access_token, auth=auth, task=current_task
        )
        try:
            tool_pages: list[Tool] = await self._list_tool_pages(generation=generation)
            action_ids_by_upstream_name: dict[str, str] = self.normalize_action_names(
                upstream_tool_names=tuple(self._tool_name(tool=tool) for tool in tool_pages),
                canonical_name_map=canonical_name_map,
            )
            action_specs: list[ConnectorActionSpecDAO] = []
            skipped_tools: list[McpSkippedToolDAO] = []
            for mcp_tool in tool_pages:
                try:
                    action_specs.append(
                        self._build_action_spec(
                            tool=mcp_tool,
                            action_id=action_ids_by_upstream_name[self._tool_name(tool=mcp_tool)],
                            read_only_upstream_tools=read_only_upstream_tools,
                            accepted_scope_sets_by_action=accepted_scope_sets_by_action or {},
                        )
                    )
                except UnsupportedToolInputSchemaError as error:
                    skipped_tools.append(self._skip_tool(error=error))
            self._skipped_tools = tuple(skipped_tools)
            return tuple(action_specs)
        finally:
            await self._release_caller(generation=generation, task=current_task)

    async def call_tool(
        self,
        *,
        credential_version: int,
        access_token: Optional[str],
        upstream_tool_name: str,
        arguments: dict[str, object],
        action_class: ConnectorActionClass,
        timeout_seconds: float = _DEFAULT_MCP_TIMEOUT_SECONDS,
        reconciliation_ids: Optional[dict[str, str]] = None,
    ) -> ConnectorActionResultDAO:
        """Call exactly once with an admitted token and preserve post-write uncertainty.

        Args:
            credential_version (int): Credential generation admitted by ConnectorService.
            access_token (Optional[str]): Already-admitted token; MCP SDK OAuth is never attached.
            upstream_tool_name (str): Exact case-sensitive server tool name.
            arguments (dict[str, object]): Exact wire arguments: raw READ input or frozen prepared input.
            action_class (ConnectorActionClass): Whether an ambiguous outcome may follow a side effect.
            timeout_seconds (float): Server call deadline in seconds. Defaults to 30.0.
            reconciliation_ids (Optional[dict[str, str]]): Same per-call recovery accumulator from execution
                context. Defaults to None.

        Returns:
            ConnectorActionResultDAO: Redacted structured/text result with truthful async-task state.

        Raises:
            ConnectorReauthRequiredError: The resource returns HTTP 401 or explicit reauth code.
            ConnectorScopeError: The resource returns HTTP 403 insufficient_scope or explicit scope code.
            ConnectorUncertainWriteError: A dispatched mutation's outcome cannot be established.
            ConnectorTransportError: Transport failure or an unclassified MCP tool error occurs.
            asyncio.CancelledError: Cancellation propagates and is never retried.
        """
        call_reconciliation_ids: dict[str, str] = reconciliation_ids if reconciliation_ids is not None else {}
        current_task: asyncio.Task[object] = self._require_current_task()
        generation: _McpTransportGeneration = await self._admit_caller(
            credential_version=credential_version, access_token=access_token, auth=None, task=current_task
        )
        try:
            call_result: CallToolResult = await self._dispatch_tool_call(
                generation=generation,
                upstream_tool_name=upstream_tool_name,
                arguments=arguments,
                timeout_seconds=timeout_seconds,
                action_class=action_class,
                reconciliation_ids=call_reconciliation_ids,
            )
            return self._build_dispatched_result(
                upstream_tool_name=upstream_tool_name,
                call_result=call_result,
                action_class=action_class,
                reconciliation_ids=call_reconciliation_ids,
            )
        finally:
            await self._release_caller(generation=generation, task=current_task)

    async def close(self) -> None:
        """Seal the client, cancel and join other in-flight callers, then close every generation.

        Raises:
            ConnectorTransportError: A transport or stderr reader failed during orderly cleanup
                (``mcp_transport_cleanup_failed``); every generation is still closed first.
            asyncio.CancelledError: The closer was cancelled; raised after all owned cleanup settled.
        """
        async with self._close_lock:
            if self._closed:
                return
            async with self._generation_lock:
                self._closed = True
                generations: list[_McpTransportGeneration] = [*self._retired_generations]
                if self._active_generation is not None:
                    generations.append(self._active_generation)
                self._active_generation = None
                self._retired_generations = []
                for generation in generations:
                    generation.retire()
            current_task: Optional[asyncio.Task[object]] = asyncio.current_task()
            other_callers: tuple[asyncio.Task[object], ...] = tuple(
                caller
                for generation in generations
                for caller in generation.active_tasks
                if caller is not current_task
            )
            for caller in other_callers:
                caller.cancel()
            await _join_despite_cancellation(awaitables=other_callers)
            for generation in generations:
                await self._close_generation(generation=generation)
            if self._cleanup_failures:
                raise ConnectorTransportError("mcp_transport_cleanup_failed")

    @staticmethod
    def normalize_action_names(
        *, upstream_tool_names: tuple[str, ...], canonical_name_map: dict[str, str]
    ) -> dict[str, str]:
        """Map upstream names to bounded unique Slo action IDs or fail closed on collisions."""
        action_ids_by_upstream_name: dict[str, str] = {}
        seen_action_ids: set[str] = set()
        for upstream_tool_name in upstream_tool_names:
            action_id: str = canonical_name_map.get(
                upstream_tool_name, McpConnectorClient._normalize_action_id(upstream_tool_name)
            )
            if not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", action_id) or action_id in seen_action_ids:
                raise ConnectorConfigError("duplicate_mcp_action_id")
            action_ids_by_upstream_name[upstream_tool_name] = action_id
            seen_action_ids.add(action_id)
        if set(canonical_name_map) - set(upstream_tool_names):
            raise ConnectorConfigError("unknown_mcp_name_mapping")
        return action_ids_by_upstream_name

    @staticmethod
    def _normalize_action_id(upstream_tool_name: str) -> str:
        """Convert camel, punctuation and leading digits into one bounded canonical action ID."""
        snake_case_name: str = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", upstream_tool_name).lower()
        normalized_name: str = _MCP_ACTION_UNDERSCORES_RE.sub(
            "_", _MCP_ACTION_ID_RE.sub("_", snake_case_name)
        ).strip("_")
        if not normalized_name or not normalized_name[0].isalpha():
            normalized_name = f"mcp_{normalized_name}"
        return normalized_name[:64].rstrip("_")

    @staticmethod
    def _require_current_task() -> asyncio.Task[object]:
        """Return the calling task, which is the unit admitted to and cancelled by a generation."""
        current_task: Optional[asyncio.Task[object]] = asyncio.current_task()
        if current_task is None:
            raise ConnectorTransportError("mcp_client_requires_task")
        return current_task

    async def _admit_caller(
        self,
        *,
        credential_version: int,
        access_token: Optional[str],
        auth: Optional[httpx.Auth],
        task: asyncio.Task[object],
    ) -> _McpTransportGeneration:
        """Borrow or open the requested credential generation and admit the caller under one lock.

        Admission happens under the same lock as rotation, so a concurrent newer generation can never
        close this session between selection and registration. Opening also holds the lock; that
        serializes rotation, never an in-flight call.
        """
        async with self._generation_lock:
            if self._closed:
                raise ConnectorTransportError("mcp_client_closed")
            active_generation: Optional[_McpTransportGeneration] = self._active_generation
            if active_generation is not None and credential_version < active_generation.version:
                raise ConnectorStaleAuthorizationError("stale_mcp_credential_version")
            if (
                active_generation is not None
                and credential_version == active_generation.version
                and active_generation.is_reusable
            ):
                active_generation.admit(task=task)
                return active_generation
            next_generation: _McpTransportGeneration = _McpTransportGeneration(
                version=credential_version,
                config=self._config,
                secret_redactor=self._secret_redactor,
                access_token=access_token,
                auth=auth,
            )
            await next_generation.start()
            self._stderr_pipe = next_generation.stderr_pipe or self._stderr_pipe
            self._active_generation = next_generation
            next_generation.admit(task=task)
            if active_generation is not None:
                active_generation.retire()
                self._retired_generations.append(active_generation)
                await self._close_generation_if_unused(generation=active_generation)
            return next_generation

    async def _release_caller(
        self, *, generation: _McpTransportGeneration, task: asyncio.Task[object]
    ) -> None:
        """Remove one caller and close a retired generation after its final caller leaves."""
        async with self._generation_lock:
            generation.release(task=task)
            await self._close_generation_if_unused(generation=generation)

    async def _close_generation_if_unused(self, *, generation: _McpTransportGeneration) -> None:
        """Close one retired generation only when no admitted caller still depends on it."""
        if not generation.is_closable or generation not in self._retired_generations:
            return
        self._retired_generations.remove(generation)
        await self._close_generation(generation=generation)

    async def _close_generation(self, *, generation: _McpTransportGeneration) -> None:
        """Close one generation and retain an unexpected cleanup failure for ``close()`` to report."""
        cleanup_failure: Optional[BaseException] = await generation.close()
        if cleanup_failure is not None:
            self._cleanup_failures.append(cleanup_failure)

    async def _list_tool_pages(self, *, generation: _McpTransportGeneration) -> list[Tool]:
        """Collect at most 500 tools from at most 50 unique MCP cursors."""
        mcp_tools: list[Tool] = []
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()
        for _page_number in range(_MAX_MCP_PAGES):
            page: ListToolsResult = await self._request_discovery_page(generation=generation, cursor=cursor)
            mcp_tools.extend(page.tools)
            if len(mcp_tools) > _MAX_MCP_TOOLS:
                raise ConnectorConfigError("mcp_tool_limit_exceeded")
            next_cursor: Optional[str] = page.nextCursor
            if next_cursor is None:
                return mcp_tools
            if next_cursor in seen_cursors:
                raise ConnectorConfigError("mcp_cursor_loop")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ConnectorConfigError("mcp_page_limit_exceeded")

    @staticmethod
    async def _request_discovery_page(
        *, generation: _McpTransportGeneration, cursor: Optional[str]
    ) -> ListToolsResult:
        """Request one discovery page; discovery has no side effects, so failures are plain errors."""
        try:
            return await generation.run_request(request=generation.session.list_tools(cursor=cursor))
        except asyncio.CancelledError:
            raise
        except _McpTransportEndedError as ended:
            if ended.http_rejection is not None:
                raise ended.http_rejection.to_connector_error() from None
            raise ConnectorTransportError("mcp_transport_error") from None
        except (McpError, ValidationError):
            raise ConnectorConfigError("mcp_discovery_response_invalid") from None
        except Exception:
            raise ConnectorTransportError("mcp_transport_error") from None

    async def _dispatch_tool_call(
        self,
        *,
        generation: _McpTransportGeneration,
        upstream_tool_name: str,
        arguments: dict[str, object],
        timeout_seconds: float,
        action_class: ConnectorActionClass,
        reconciliation_ids: dict[str, str],
    ) -> CallToolResult:
        """Send one ``tools/call`` and classify every failure by what the server could have done.

        The SDK validates structured output against the tool's ``outputSchema`` after receiving the
        response and raises ``RuntimeError``; after a mutation that is uncertainty, not failure.
        Only a recorded HTTP refusal proves a mutation was not processed.
        """
        try:
            return await generation.run_request(
                request=generation.session.call_tool(
                    name=upstream_tool_name,
                    arguments=arguments,
                    read_timeout_seconds=timedelta(seconds=timeout_seconds),
                )
            )
        except asyncio.CancelledError:
            raise
        except _McpTransportEndedError as ended:
            if ended.http_rejection is not None and ended.http_rejection.proves_request_not_processed:
                raise ended.http_rejection.to_connector_error() from None
            raise self._dispatch_failure(
                error_code="mcp_transport_error",
                action_class=action_class,
                reconciliation_ids=reconciliation_ids,
            ) from None
        except (RuntimeError, ValidationError):
            raise self._dispatch_failure(
                error_code="mcp_output_validation_failed",
                action_class=action_class,
                reconciliation_ids=reconciliation_ids,
            ) from None
        except Exception:
            raise self._dispatch_failure(
                error_code="mcp_transport_error",
                action_class=action_class,
                reconciliation_ids=reconciliation_ids,
            ) from None

    @staticmethod
    def _dispatch_failure(
        *, error_code: str, action_class: ConnectorActionClass, reconciliation_ids: dict[str, str]
    ) -> ConnectorError:
        """Build a read failure, or an uncertain write carrying the call's recovery handles."""
        if action_class is not ConnectorActionClass.MUTATING:
            return ConnectorTransportError(error_code)
        uncertain_error: ConnectorUncertainWriteError = ConnectorUncertainWriteError(
            "mcp_mutation_outcome_uncertain"
        )
        setattr(uncertain_error, "reconciliation_ids", dict(reconciliation_ids))
        return uncertain_error

    def _build_dispatched_result(
        self,
        *,
        upstream_tool_name: str,
        call_result: CallToolResult,
        action_class: ConnectorActionClass,
        reconciliation_ids: dict[str, str],
    ) -> ConnectorActionResultDAO:
        """Map a received reply; a mutation whose reply cannot be represented stays uncertain."""
        if call_result.isError:
            self._raise_structured_mcp_error(structured_content=call_result.structuredContent)
        try:
            return self._build_tool_result(
                upstream_tool_name=upstream_tool_name,
                call_result=call_result,
                action_class=action_class,
                reconciliation_ids=reconciliation_ids,
            )
        except (ConnectorError, ValidationError, TypeError, ValueError):
            raise self._dispatch_failure(
                error_code="mcp_result_invalid",
                action_class=action_class,
                reconciliation_ids=reconciliation_ids,
            ) from None

    def _build_action_spec(
        self,
        *,
        tool: Tool,
        action_id: str,
        read_only_upstream_tools: tuple[str, ...],
        accepted_scope_sets_by_action: dict[str, tuple[tuple[str, ...], ...]],
    ) -> ConnectorActionSpecDAO:
        """Validate and sanitize one MCP declaration before publishing its cached shape."""
        upstream_tool_name: str = self._tool_name(tool=tool)
        input_schema: dict[str, object] = self._tool_input_schema(tool=tool)
        self._schema_policy.ensure_accepted(tool_name=upstream_tool_name, schema=input_schema)
        safe_schema: dict[str, object] = cast(
            dict[str, object], self._secret_redactor.redact_payload(payload=input_schema)
        )
        return ConnectorActionSpecDAO(
            action_id=action_id,
            upstream_tool_name=upstream_tool_name,
            description=self._redacted_tool_description(tool=tool) or f"MCP action {action_id}",
            action_class=(
                ConnectorActionClass.READ
                if upstream_tool_name in read_only_upstream_tools
                else ConnectorActionClass.MUTATING
            ),
            accepted_scope_sets=accepted_scope_sets_by_action.get(action_id, ()),
            input_json_schema=safe_schema,
        )

    def _build_tool_result(
        self,
        *,
        upstream_tool_name: str,
        call_result: CallToolResult,
        action_class: ConnectorActionClass,
        reconciliation_ids: dict[str, str],
    ) -> ConnectorActionResultDAO:
        """Map one successful MCP response to redacted safe output and explicit task completion truth."""
        structured_content: object = call_result.structuredContent or {}
        redacted_structured: object = self._secret_redactor.redact_payload(payload=structured_content)
        redacted_content: list[object] = [
            self._secret_redactor.redact_payload(payload=content_block.model_dump(mode="json"))
            for content_block in call_result.content
        ]
        response_data: dict[str, object] = (
            dict(redacted_structured) if isinstance(redacted_structured, dict) else {}
        )
        if redacted_content:
            response_data["content"] = redacted_content
        response_bytes: bytes = canonical_json_bytes(value=response_data)
        warnings: tuple[str, ...] = ()
        if len(response_bytes) > _MAX_MCP_RESULT_BYTES:
            response_data = {
                "truncated": True,
                "content_prefix": response_bytes[:_MAX_MCP_RESULT_BYTES].decode("utf-8", errors="ignore"),
            }
            warnings = ("mcp_result_truncated",)
        task_id: Optional[str] = self._async_task_id(structured_content=redacted_structured)
        if task_id is not None:
            reconciliation_ids["task_id"] = task_id
            return ConnectorActionResultDAO(
                connector_id="mcp_server",
                action_id=upstream_tool_name,
                summary="MCP server accepted asynchronous work",
                data=response_data,
                write_outcome="partial",
                reconciliation_ids=dict(reconciliation_ids),
                warnings=warnings,
                is_async_task=True,
            )
        return ConnectorActionResultDAO(
            connector_id="mcp_server",
            action_id=upstream_tool_name,
            summary=(
                "MCP tool completed"
                if action_class is ConnectorActionClass.MUTATING
                else "MCP tool returned data"
            ),
            data=response_data,
            reconciliation_ids=dict(reconciliation_ids),
            warnings=warnings,
        )

    @staticmethod
    def _raise_structured_mcp_error(*, structured_content: object) -> None:
        """Classify an ``isError`` reply only by explicit ``structuredContent.error_code``, never prose."""
        error_code: object = (
            structured_content.get("error_code") if isinstance(structured_content, dict) else None
        )
        if error_code == "reauth_required":
            raise ConnectorReauthRequiredError("mcp_reauth_required")
        if error_code == "insufficient_scope":
            raise ConnectorScopeError("mcp_insufficient_scope")
        raise ConnectorTransportError("mcp_tool_error")

    @staticmethod
    def _async_task_id(*, structured_content: object) -> Optional[str]:
        """Return an explicitly accepted task handle, never inferring from arbitrary IDs."""
        if not isinstance(structured_content, dict):
            return None
        task_id: object = structured_content.get("task_id")
        task_status: object = structured_content.get("status")
        if isinstance(task_id, str) and task_id and task_status in {"accepted", "pending", "queued"}:
            return task_id
        return None

    @staticmethod
    def _tool_name(*, tool: Tool) -> str:
        """Require one non-empty bounded MCP upstream name before mapping it."""
        if not tool.name or len(tool.name) > 128:
            raise ConnectorConfigError("invalid_mcp_tool_name")
        return tool.name

    @staticmethod
    def _tool_input_schema(*, tool: Tool) -> dict[str, object]:
        """Detach one MCP input schema without accepting non-object wire values."""
        input_schema: object = tool.inputSchema
        if not isinstance(input_schema, dict):
            raise ConnectorConfigError("unsupported_input_schema")
        return cast(dict[str, object], input_schema)

    def _skip_tool(self, *, error: UnsupportedToolInputSchemaError) -> McpSkippedToolDAO:
        """Record one rejected tool with a terminal-safe, redacted name and reason, and log it."""
        skipped_tool: McpSkippedToolDAO = McpSkippedToolDAO(
            tool_name=self._terminal_safe_text(text=error.tool_name),
            reason=self._terminal_safe_text(text=error.reason),
        )
        _LOGGER.warning("connector warning: %s", skipped_tool.warning_text())
        return skipped_tool

    def _terminal_safe_text(self, *, text: str) -> str:
        """Drop control and format characters from untrusted server text, then redact secrets."""
        printable_text: str = "".join(
            character for character in text if not unicodedata.category(character).startswith("C")
        )
        return self._secret_redactor.redact_text(text=printable_text)

    def _redacted_tool_description(self, *, tool: Tool) -> str:
        """Return a bounded sanitized description from untrusted server metadata."""
        raw_description: str = tool.description or tool.title or tool.name
        return self._secret_redactor.redact_text(text=raw_description)[:2048]
