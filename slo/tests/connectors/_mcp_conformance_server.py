"""Concrete local MCP protocol peer with observable dispatch and effect counters.

HTTP mode serves the public SDK ``StreamableHTTPSessionManager``; OAuth mode adds the public SDK
authorization-server routes (DCR, PKCE-verifying token endpoint, RFC 9728 resource metadata) backed
by an in-memory provider. Stdio mode runs the same tools over a real child process.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Optional

import uvicorn
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.types import CallToolResult, TextContent, Tool
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.routing import BaseRoute, Mount
from starlette.types import Message, Receive, Scope, Send

CONFORMANCE_SECRET = "stdio-conformance-secret-token"
EXPIRED_TOKEN = "sample-expired-token"
SERVER_ERROR_TOOL = "sample-server-error-after-effect"
_MUTATING_TOOLS = frozenset({"sampleCreateItem", "sample-async-job", "sample-output-schema-mismatch"})


class ConformanceAuthorizationServer:
    """In-memory OAuth 2.1 provider for the public SDK authorization routes (auto-approving user)."""

    def __init__(self, *, first_access_token_lifetime_seconds: int) -> None:
        """Start with no clients; the first issued access token may be short-lived to force refresh."""
        self._first_lifetime_seconds: int = first_access_token_lifetime_seconds
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.access_tokens: dict[str, AccessToken] = {}
        self.refresh_tokens: dict[str, RefreshToken] = {}
        self.issued_access_tokens: list[str] = []
        self.refresh_grant_count: int = 0

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        """Return one dynamically registered client."""
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Store one DCR registration."""
        assert client_info.client_id is not None
        self.clients[client_info.client_id] = client_info

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Approve immediately and redirect to the client's registered loopback URI with code + state."""
        code: str = f"code-{secrets.token_urlsafe(16)}"
        assert client.client_id is not None
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + 300,
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[AuthorizationCode]:
        """Return an unexpired code for PKCE verification by the SDK token handler."""
        return self.codes.get(authorization_code)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """Consume one code and issue access + refresh tokens."""
        self.codes.pop(authorization_code.code, None)
        return self._issue(
            client_id=authorization_code.client_id,
            scopes=authorization_code.scopes,
            lifetime_seconds=self._first_lifetime_seconds,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[RefreshToken]:
        """Return one live refresh token."""
        return self.refresh_tokens.get(refresh_token)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        """Rotate: revoke the used refresh token and issue a long-lived generation."""
        self.refresh_grant_count += 1
        self.refresh_tokens.pop(refresh_token.token, None)
        return self._issue(
            client_id=refresh_token.client_id, scopes=scopes or refresh_token.scopes, lifetime_seconds=3600
        )

    async def load_access_token(self, token: str) -> Optional[AccessToken]:
        """Return one live access token."""
        return self.access_tokens.get(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Forget a token."""
        self.access_tokens.pop(token.token, None)
        self.refresh_tokens.pop(token.token, None)

    def _issue(self, *, client_id: str, scopes: list[str], lifetime_seconds: int) -> OAuthToken:
        """Issue one opaque access/refresh pair and remember both."""
        access_token: str = f"oauth-access-{secrets.token_urlsafe(12)}"
        refresh_token: str = f"oauth-refresh-{secrets.token_urlsafe(12)}"
        self.access_tokens[access_token] = AccessToken(token=access_token, client_id=client_id, scopes=scopes)
        self.refresh_tokens[refresh_token] = RefreshToken(
            token=refresh_token, client_id=client_id, scopes=scopes
        )
        self.issued_access_tokens.append(access_token)
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=lifetime_seconds,
            scope=" ".join(scopes) or None,
            refresh_token=refresh_token,
        )


class McpConformanceServer:
    """Own a real local server; no internal SDK monkeypatches are needed."""

    def __init__(
        self,
        *,
        park_tool_name: Optional[str] = None,
        bad_schema: bool = False,
        oauth: bool = False,
        first_access_token_lifetime_seconds: int = 3600,
        required_bearer_token: Optional[str] = None,
        extra_tools: tuple[Tool, ...] = (),
    ) -> None:
        """Capture the selected fault/auth mode and initialize public test observations.

        ``extra_tools`` are published after the standard tools; calling one echoes its arguments.
        """
        self._park_tool_name = park_tool_name
        self._bad_schema = bad_schema
        self._extra_tools: tuple[Tool, ...] = extra_tools
        self._park_started = asyncio.Event()
        self._park_release = asyncio.Event()
        self._server: Optional[uvicorn.Server] = None
        self._server_task: Optional[asyncio.Task[None]] = None
        self.authorization_server: Optional[ConformanceAuthorizationServer] = (
            ConformanceAuthorizationServer(
                first_access_token_lifetime_seconds=first_access_token_lifetime_seconds
            )
            if oauth
            else None
        )
        self.url = ""
        self.tool_call_count = 0
        self.mutation_count = 0
        self.list_tools_count = 0
        self.observed_authorization: list[str] = []
        self.observed_list_authorization: list[str] = []
        self.require_auth: bool = oauth
        self.refuse_posts_with: Optional[tuple[int, bytes]] = None
        self.required_bearer_token: Optional[str] = required_bearer_token
        self.rejection_status: int = 401
        self.server = Server("Slo conformance")
        self.server.list_tools()(self.list_tools)
        self.server.call_tool(validate_input=False)(self.call_tool)

    async def __aenter__(self) -> "McpConformanceServer":
        """Start the public SDK HTTP session manager (plus optional OAuth routes) on an ephemeral port."""
        manager = StreamableHTTPSessionManager(app=self.server, stateless=True, json_response=True)
        listen_socket: socket.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listen_socket.bind(("127.0.0.1", 0))
        origin: str = f"http://127.0.0.1:{listen_socket.getsockname()[1]}"
        self.url = f"{origin}/mcp/"

        @asynccontextmanager
        async def lifespan(app: Starlette) -> AsyncIterator[None]:
            """Own SDK manager tasks for the local app lifetime."""
            async with manager.run():
                yield

        routes: list[BaseRoute] = [
            *self._oauth_routes(origin=origin),
            Mount("/mcp", app=self._endpoint(manager=manager)),
        ]
        app = Starlette(routes=routes, lifespan=lifespan)
        self._server = uvicorn.Server(
            uvicorn.Config(app=app, log_level="critical", access_log=False, lifespan="on")
        )
        self._server_task = asyncio.create_task(self._server.serve(sockets=[listen_socket]))
        async with asyncio.timeout(5):
            while not self._server.started:
                await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *exception_info: object) -> None:
        """Release pending handlers and join the owned server."""
        self.release_parked_tool_call()
        if self._server is not None:
            self._server.should_exit = True
        if self._server_task is not None:
            await self._server_task

    async def wait_for_parked_tool_call(self) -> None:
        """Wait boundedly for actual remote dispatch."""
        async with asyncio.timeout(5):
            await self._park_started.wait()

    def release_parked_tool_call(self) -> None:
        """Let the first parked call complete."""
        self._park_release.set()

    def _oauth_routes(self, *, origin: str) -> list[BaseRoute]:
        """Return SDK DCR/authorize/token and protected-resource metadata routes in OAuth mode."""
        if self.authorization_server is None:
            return []
        issuer: AnyHttpUrl = AnyHttpUrl(f"{origin}/")
        return [
            *create_auth_routes(
                provider=self.authorization_server,
                issuer_url=issuer,
                client_registration_options=ClientRegistrationOptions(enabled=True),
            ),
            *create_protected_resource_routes(
                resource_url=AnyHttpUrl(self.url), authorization_servers=[issuer]
            ),
        ]

    def _endpoint(
        self, *, manager: StreamableHTTPSessionManager
    ) -> Callable[[Scope, Receive, Send], Awaitable[None]]:
        """Build the observing ASGI endpoint in front of the SDK session manager."""

        async def endpoint(scope: Scope, receive: Receive, send: Send) -> None:
            """Observe POST JSON, apply configured HTTP refusals, then delegate to the SDK."""
            body = bytearray()
            while True:
                message: Message = await receive()
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    break
            payload = json.loads(body) if body else {}
            authorization: str = dict(scope["headers"]).get(b"authorization", b"").decode()
            refusal: Optional[tuple[int, bytes]] = self._http_refusal(
                payload=payload, authorization=authorization
            )
            if refusal is not None:
                await send(
                    {
                        "type": "http.response.start",
                        "status": refusal[0],
                        "headers": [(b"www-authenticate", refusal[1])],
                    }
                )
                await send({"type": "http.response.body", "body": b""})
                return
            delivered = False

            async def replay() -> Message:
                """Deliver the buffered request once, then pass through disconnect events."""
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

            await manager.handle_request(scope, replay, send)

        return endpoint

    def _http_refusal(self, *, payload: dict, authorization: str) -> Optional[tuple[int, bytes]]:
        """Decide an HTTP-layer refusal and record the observations it implies."""
        if payload.get("method") == "tools/list":
            self.list_tools_count += 1
            self.observed_list_authorization.append(authorization)
        if self.refuse_posts_with is not None:
            return self.refuse_posts_with
        if self.required_bearer_token is not None and authorization != f"Bearer {self.required_bearer_token}":
            return self.rejection_status, b'Bearer error="invalid_token"'
        is_tool_call: bool = payload.get("method") == "tools/call"
        if is_tool_call:
            self.observed_authorization.append(authorization)
        bearer: str = authorization.removeprefix("Bearer ")
        if (
            self.require_auth
            and self.authorization_server is not None
            and bearer not in self.authorization_server.access_tokens
        ):
            metadata_url: str = str(build_resource_metadata_url(AnyHttpUrl(self.url)))
            return 401, f'Bearer error="invalid_token", resource_metadata="{metadata_url}"'.encode()
        if bearer == EXPIRED_TOKEN:
            return 401, b'Bearer error="invalid_token"'
        if not is_tool_call:
            return None
        if bearer in {"sample-http-401-token", "sample-http-403-token"}:
            self.tool_call_count += 1
            return (401 if bearer.endswith("401-token") else 403), b'Bearer error="insufficient_scope"'
        if payload.get("params", {}).get("name") == SERVER_ERROR_TOOL:
            self.tool_call_count += 1
            self.mutation_count += 1
            return 500, b""
        return None

    async def list_tools(self) -> list[Tool]:
        """Publish exact wire schemas including one opt-in unsupported declaration."""
        names = {
            "sample-read-item": "item_id",
            "sampleCreateItem": "title",
            "sample-async-job": "title",
            "sample-output-schema-mismatch": None,
            "sample-unknown-error": None,
            "sample-reauth-error": None,
            "sample-scope-error": None,
            "sample-echo-structured": "error_code",
            SERVER_ERROR_TOOL: "title",
        }
        tools: list[Tool] = []
        for name, parameter in names.items():
            schema = {"type": "object", "properties": {parameter: {"type": "string"}} if parameter else {}}
            if parameter:
                schema["required"] = [parameter]
            output = (
                {"type": "object", "properties": {"expected": {"type": "string"}}, "required": ["expected"]}
                if name == "sample-output-schema-mismatch"
                else None
            )
            tools.append(
                Tool(
                    name=name,
                    inputSchema=schema,
                    outputSchema=output,
                    description=f"Example {CONFORMANCE_SECRET}",
                )
            )
        if self._bad_schema:
            tools.append(
                Tool(name="sample-bad-schema", inputSchema={"type": "object", "properties": {}, "allOf": []})
            )
        return [*tools, *self._extra_tools]

    async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
        """Record effects before returning exact error, task or malformed output frames."""
        self.tool_call_count += 1
        if name == self._park_tool_name and not self._park_started.is_set():
            self._park_started.set()
            await self._park_release.wait()
        if name == "sample-read-item":
            print(f"child stderr token={CONFORMANCE_SECRET}", file=sys.stderr, flush=True)
            data = {"item_id": arguments["item_id"]}
        elif name == "sample-echo-structured" or name in {tool.name for tool in self._extra_tools}:
            data = dict(arguments)
        elif name in _MUTATING_TOOLS:
            self.mutation_count += 1
            data = (
                {"item_id": "created"}
                if name == "sampleCreateItem"
                else (
                    {"task_id": "task-42", "status": "accepted"}
                    if name == "sample-async-job"
                    else {"unexpected": "effect-recorded"}
                )
            )
        else:
            code = {"sample-reauth-error": "reauth_required", "sample-scope-error": "insufficient_scope"}.get(
                name
            )
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text="untrusted prose")],
                structuredContent={"error_code": code} if code else None,
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(data))], structuredContent=data
        )


async def _run_stdio_server() -> None:
    """Serve the same concrete protocol over real child stdin/stdout."""
    fixture = McpConformanceServer()
    async with stdio_server() as (reader, writer):
        await fixture.server.run(reader, writer, fixture.server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(_run_stdio_server())
