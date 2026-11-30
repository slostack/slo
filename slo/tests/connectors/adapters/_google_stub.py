"""Local loopback stub for Google OAuth, OIDC UserInfo and Gmail REST endpoints."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import aiohttp
from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field

from src.auth.oauth_flow import AuthorizationPresentationDAO


class StubGoogleResponseDAO(BaseModel):
    """One scripted HTTP response served by the stub."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    status: int = Field(default=200, description="HTTP status code to return.")
    json_body: object = Field(default=None, description="JSON body to serialize, when raw_body is unset.")
    raw_body: Optional[bytes] = Field(default=None, description="Exact response bytes, overriding json_body.")
    delay_seconds: float = Field(
        default=0.0, description="Delay before responding, to force client timeouts."
    )


class RecordedGoogleRequestDAO(BaseModel):
    """One request observed by the stub."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    method: str = Field(description="HTTP method.")
    path: str = Field(description="Request path without query.")
    query: dict[str, list[str]] = Field(description="Parsed query parameters.")
    authorization: Optional[str] = Field(default=None, description="Authorization header, when sent.")
    form: dict[str, str] = Field(default_factory=dict, description="Form body values, when form-encoded.")
    json_body: object = Field(default=None, description="Parsed JSON body, when JSON was sent.")


class StubGoogleServer:
    """Serve scripted responses keyed by ``"METHOD /path"`` and record every request."""

    def __init__(self) -> None:
        """Create an unbound stub with no scripted responses."""
        self.responses: dict[str, list[StubGoogleResponseDAO]] = {}
        self.requests: list[RecordedGoogleRequestDAO] = []
        self._runner: Optional[web.AppRunner] = None
        self._base_url: Optional[str] = None

    async def __aenter__(self) -> "StubGoogleServer":
        """Bind to an ephemeral loopback port."""
        app: web.Application = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app=app, access_log=None)
        await self._runner.setup()
        site: web.TCPSite = web.TCPSite(runner=self._runner, host="127.0.0.1", port=0)
        await site.start()
        server: Any = site._server
        self._base_url = f"http://127.0.0.1:{int(server.sockets[0].getsockname()[1])}"
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        """Release the listener."""
        if self._runner is not None:
            await self._runner.cleanup()

    @property
    def base_url(self) -> str:
        """Return the bound base URL."""
        if self._base_url is None:
            raise RuntimeError("stub not started")
        return self._base_url

    def script(self, *, route: str, responses: list[StubGoogleResponseDAO]) -> None:
        """Serve ``responses`` in order for ``route``; the last one repeats."""
        self.responses[route] = list(responses)

    def requests_for(self, *, route: str) -> list[RecordedGoogleRequestDAO]:
        """Return recorded requests matching ``"METHOD /path"``."""
        method, path = route.split(" ", maxsplit=1)
        return [request for request in self.requests if request.method == method and request.path == path]

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        """Record the request then serve its scripted response."""
        body: bytes = await request.read()
        form: dict[str, str] = {}
        json_body: object = None
        if request.content_type == "application/x-www-form-urlencoded":
            form = {key: values[0] for key, values in parse_qs(body.decode("utf-8")).items()}
        elif body:
            json_body = json.loads(body)
        self.requests.append(
            RecordedGoogleRequestDAO(
                method=request.method,
                path=request.path,
                query={key: request.query.getall(key) for key in request.query.keys()},
                authorization=request.headers.get("Authorization"),
                form=form,
                json_body=json_body,
            )
        )
        queue: list[StubGoogleResponseDAO] = self.responses.get(f"{request.method} {request.path}", [])
        if not queue:
            return web.json_response({"error": "not_found"}, status=404)
        response: StubGoogleResponseDAO = queue.pop(0) if len(queue) > 1 else queue[0]
        if response.delay_seconds:
            await asyncio.sleep(response.delay_seconds)
        if response.raw_body is not None:
            return web.Response(
                body=response.raw_body, status=response.status, content_type="application/json"
            )
        return web.json_response(response.json_body, status=response.status)


class LoopbackRedirectCallbacks:
    """Complete OAuth by sending the presented state back to the connector's loopback listener."""

    def __init__(self, *, authorization_code: str = "stub-auth-code-0001") -> None:
        """Remember the code to return and record presented authorize URLs."""
        self.authorization_code: str = authorization_code
        self.authorize_urls: list[str] = []

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Deliver a valid redirect to the listener, as Google's consent page would."""
        self.authorize_urls.append(presentation.authorize_url)
        query: dict[str, list[str]] = parse_qs(urlsplit(presentation.authorize_url).query)
        redirect_url: str = (
            f"{presentation.redirect_uri}?code={self.authorization_code}&state={query['state'][0]}"
        )
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url=redirect_url) as response:
                assert response.status == 200

    def authorize_query(self) -> dict[str, list[str]]:
        """Return the query of the most recent authorize URL."""
        return parse_qs(urlsplit(self.authorize_urls[-1]).query)

    async def prompt_secret(self, *, prompt_label: str, field_name: str) -> str:
        """Reject unexpected secret prompts."""
        raise AssertionError("unexpected secret prompt")

    async def prompt_text(self, *, prompt_label: str, field_name: str, default: Optional[str] = None) -> str:
        """Reject unexpected text prompts."""
        raise AssertionError("unexpected text prompt")

    async def wait_for_manual_response(self) -> str:
        """Never complete; the loopback redirect wins."""
        await asyncio.Future()
        raise AssertionError("unreachable")


class ManualPasteCallbacks(LoopbackRedirectCallbacks):
    """Simulate SSH manual paste of a (possibly hostile) redirect URL."""

    def __init__(self, *, build_pasted_url: Any) -> None:
        """Store a callable ``(redirect_uri, state) -> str`` producing the pasted text."""
        super().__init__()
        self._build_pasted_url: Any = build_pasted_url
        self._pasted: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def present_authorization(
        self, *, presentation: AuthorizationPresentationDAO, is_graphical_host: bool
    ) -> None:
        """Record the URL and prepare the pasted response; never hit the listener."""
        self.authorize_urls.append(presentation.authorize_url)
        state: str = parse_qs(urlsplit(presentation.authorize_url).query)["state"][0]
        self._pasted.set_result(self._build_pasted_url(presentation.redirect_uri, state))

    async def wait_for_manual_response(self) -> str:
        """Return the pasted redirect text."""
        return await self._pasted


def google_token_response(
    *, scope: Optional[str], refresh_token: Optional[str] = "stub-refresh-token-0001", access_number: int = 1
) -> StubGoogleResponseDAO:
    """Build a successful Google token endpoint response."""
    body: dict[str, object] = {
        "access_token": f"stub-access-token-{access_number:04d}",
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    if scope is not None:
        body["scope"] = scope
    return StubGoogleResponseDAO(json_body=body)


def google_userinfo_response(
    *, sub: object = "google-sub-0001", email: object = "owner@example.com", email_verified: object = True
) -> StubGoogleResponseDAO:
    """Build an OIDC UserInfo response with benign extra claims."""
    return StubGoogleResponseDAO(
        json_body={
            "sub": sub,
            "email": email,
            "email_verified": email_verified,
            "picture": "https://example.com/p.png",
            "name": "Owner",
        }
    )
