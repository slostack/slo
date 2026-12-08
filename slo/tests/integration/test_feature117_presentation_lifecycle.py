"""Feature117 built-client lifecycle: the display follows the built lane.

A built OpenAI client keeps its credential lane across ``/auth`` (existing
behaviour; no rebuild). These journeys prove the startup/usage display and
the ``/reasoning`` note read that built client's lane — not the new
credential — until something rebuilds the client, and that pool members are
read by name. Credentials are synthetic; provider HTTP is a MockTransport.
"""

import json
from pathlib import Path
from typing import Callable, Optional, cast
from unittest.mock import patch

import httpx
import pytest

from src.agents.base import LLMFactory, LLMBuildResult
from src.agents.providers.model_pool import ModelPoolDAO, ModelPoolEntryDAO
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.tools.echo import echo_tool
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_resolver import CredentialResolver
from src.auth.credential_store import CredentialStore
from src.tui.slash_router import SlashRouter
from tests.agents.providers.feature89_responses import answer_frames
from tests.agents.providers.test_openai_codex import _build_jwt, _oauth_cred

_PLATFORM_URL = "https://api.openai.com/v1/responses"
_CODEX_URL = "https://chatgpt.com/backend-api/codex/responses"


def _respond_ok(requests: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    """Return a responder that captures each request and answers one SSE script.

    Args:
        requests (list[httpx.Request]): Capture list appended per provider call.

    Returns:
        Callable[[httpx.Request], httpx.Response]: MockTransport handler.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        """Capture the request and stream the scripted answer."""
        requests.append(request)
        model = json.loads(request.content)["model"]
        return httpx.Response(
            status_code=200,
            headers={"content-type": "text/event-stream"},
            content=answer_frames(model_name=model),
        )

    return respond


def _persist_oauth(*, store: CredentialStore) -> None:
    """Persist the synthetic OAuth credential with the account claim.

    Args:
        store (CredentialStore): Real store under the test's temp home.
    """
    store.persist(
        cred=_oauth_cred(
            access_token=_build_jwt(
                claims={"https://api.openai.com/auth": {"chatgpt_account_id": "fixture-117-account"}}
            )
        )
    )


def _apply_lane_credential(*, oauth: bool, store: CredentialStore) -> None:
    """Switch the effective OpenAI credential to one lane.

    The suite-wide ``isolated_catalog`` pins the resolver's env-var mapping
    to ``None``, so lane precedence here is the stored row only — the same
    precedence the factory's build-time capture uses (env wins over the
    store; the suite fixture neutralizes env). OAuth and API-key rows share
    one released file keyed by provider, so each switch overwrites that row.

    Args:
        oauth (bool): ``True`` for a stored OAuth row; ``False`` for a
            stored API-key row.
        store (CredentialStore): Real credential store.
    """
    store.remove(provider=ProviderName.OPENAI)
    if oauth:
        _persist_oauth(store=store)
        return
    store.persist(
        cred=CredentialDAO(
            provider=ProviderName.OPENAI, auth_type=AuthType.API_KEY, access_token="fixture-117-key"
        )
    )


def _assert_platform_terra_off(*, request: httpx.Request) -> None:
    """Assert one request is a Platform Terra-off wire.

    Args:
        request (httpx.Request): Captured provider request.
    """
    assert str(request.url) == _PLATFORM_URL
    body = json.loads(request.content)
    assert body["reasoning"] == {"effort": "none"}
    assert body["temperature"] == 0.1


def _assert_codex_terra_off(*, request: httpx.Request) -> None:
    """Assert one request is a Codex Terra-off wire.

    Args:
        request (httpx.Request): Captured provider request.
    """
    assert str(request.url) == _CODEX_URL
    body = json.loads(request.content)
    assert body["reasoning"] == {"effort": "low", "summary": "auto"}
    assert "temperature" not in body


def _assert_no_secret_leak(*, text: str) -> None:
    """Assert no synthetic credential material reached user-visible text.

    Args:
        text (str): Painted text, snapshot dumps, transcripts or logs.
    """
    for sentinel in ("fixture-117-key", "fixture-117-account", "rt-test", "Bearer "):
        assert sentinel not in text


@pytest.mark.parametrize("direction", ["api_key_to_oauth", "oauth_to_api_key"])
async def test_built_client_display_follows_built_lane_across_auth_change(
    isolated_catalog: CredentialStore,
    tmp_path: Path,
    direction: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """117.d.1 A5: one built client keeps its lane across /auth, both directions."""
    root = tmp_path.resolve()
    assert isolated_catalog.path.resolve().is_relative_to(root)
    starts_oauth = direction == "oauth_to_api_key"
    _apply_lane_credential(oauth=starts_oauth, store=isolated_catalog)
    requests: list[httpx.Request] = []

    async with httpx.AsyncClient(transport=httpx.MockTransport(_respond_ok(requests))) as client:
        original = cast(Callable[..., LLMBuildResult], LLMFactory.create)
        with patch.object(
            LLMFactory,
            "create",
            side_effect=lambda **kwargs: original(**{**kwargs, "http_async_client": client}),
        ):
            session = await SloAgentSession.prepare(
                config=SessionConfigDAO(
                    workdir=root,
                    model_name="gpt-6.1-terra",
                    reasoning_level="off",
                    history_root=root / "history",
                    session_id=f"117-a5-{direction}",
                    extra_tools=[echo_tool],
                )
            )
            # Wrap the unbuilt-prediction helper per instance: the class
            # patch above would unbind ``self``. The probe proves the built
            # path never predicts from the current credential.
            with patch.object(
                session,
                "_find_current_openai_auth_type",
                wraps=session._find_current_openai_auth_type,
            ) as unbuilt_lookup:
                events = [event async for event in session.invoke(text="say complete-89")]
                assert [event.content for event in events if event.kind == "run_completed"] == ["complete-89"]
                assert len(requests) == 1
                first_lane_assert = _assert_codex_terra_off if starts_oauth else _assert_platform_terra_off
                first_lane_assert(request=requests[0])
                built_effort = "low" if starts_oauth else "none"
                assert session.refresh_usage_snapshot().provider_effort == built_effort
                unbuilt_lookup_count_built = unbuilt_lookup.call_count

                # Auth change: the built client is not rebuilt, so the display
                # keeps the built lane and the next request matches it.
                _apply_lane_credential(oauth=not starts_oauth, store=isolated_catalog)
                assert session.refresh_usage_snapshot().provider_effort == built_effort
                listing = await SlashRouter.dispatch(line="/reasoning", session=session)
                assert listing.rendered is not None
                expected_note = "low (reasoning required)" if starts_oauth else "none (disabled)"
                assert f"effective provider effort: {expected_note}" in listing.rendered
                events = [event async for event in session.invoke(text="say complete-89 again")]
                assert [event.content for event in events if event.kind == "run_completed"] == ["complete-89"]
                assert len(requests) == 2
                first_lane_assert(request=requests[1])
                # Presentation reads the built lane, so no unbuilt credential
                # prediction (and its credential lookup) happens while built.
                assert unbuilt_lookup.call_count == unbuilt_lookup_count_built

                # Rebuild through a reasoning switch: now the display predicts
                # the new credential and the next request matches that lane.
                session.switch_reasoning_level(reasoning_level="medium")
                session.switch_reasoning_level(reasoning_level="off")
                predicted = "none" if starts_oauth else "low"
                assert session.refresh_usage_snapshot().provider_effort == predicted
                events = [event async for event in session.invoke(text="say complete-89 thrice")]
                assert [event.content for event in events if event.kind == "run_completed"] == ["complete-89"]
                assert len(requests) == 3
                third_lane_assert = _assert_platform_terra_off if starts_oauth else _assert_codex_terra_off
                third_lane_assert(request=requests[2])
                assert session.refresh_usage_snapshot().provider_effort == predicted

    events_text = "\n".join(event.model_dump_json() for event in events)
    history_text = "".join(
        artifact.read_text(encoding="utf-8") for artifact in (root / "history").rglob("*.jsonl")
    )
    _assert_no_secret_leak(text=events_text + history_text + session.usage_snapshot().model_dump_json())
    _assert_no_secret_leak(text=caplog.text)


async def test_pool_display_uses_routed_member_built_lane(
    isolated_catalog: CredentialStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """117.d.1 A6: pool display reads the routed member's built lane by name."""
    root = tmp_path.resolve()
    assert isolated_catalog.path.resolve().is_relative_to(root)
    _apply_lane_credential(oauth=False, store=isolated_catalog)
    first, second = "gpt-6.2-astra", "gpt-6.1-terra"
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Rate-limit Astra forever; answer Terra."""
        requests.append(request)
        routed = json.loads(request.content)["model"]
        if routed == first:
            return httpx.Response(
                status_code=429,
                headers={"retry-after-ms": "1"},
                json={"error": {"message": "rate limit", "type": "rate_limit"}},
            )
        if routed == second:
            return httpx.Response(
                status_code=200,
                headers={"content-type": "text/event-stream"},
                content=answer_frames(model_name=second),
            )
        return httpx.Response(status_code=400, json={"error": {"message": "finite script exhausted"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        original = cast(Callable[..., LLMBuildResult], LLMFactory.create)
        with patch.object(
            LLMFactory,
            "create",
            side_effect=lambda **kwargs: original(**{**kwargs, "http_async_client": client}),
        ):
            pool = ModelPoolDAO(
                entries=[
                    ModelPoolEntryDAO(model_name=first, priority=0, provider=ProviderName.OPENAI),
                    ModelPoolEntryDAO(model_name=second, priority=1, provider=ProviderName.OPENAI),
                ]
            )
            session = await SloAgentSession.prepare(
                config=SessionConfigDAO(
                    workdir=root,
                    model_pool_dao=pool,
                    reasoning_level="off",
                    history_root=root / "history",
                    session_id="117-a6-pool",
                    extra_tools=[echo_tool],
                )
            )
            events = [event async for event in session.invoke(text="run complete-89")]
            assert [event.content for event in events if event.kind == "run_completed"] == ["complete-89"]
            assert not any(event.kind == "run_failed" for event in events)
            snapshot = session.refresh_usage_snapshot()
            assert snapshot.active_model_name == second
            assert snapshot.provider_effort == "none"

            # Auth change: the routed member keeps its built Platform lane.
            _apply_lane_credential(oauth=True, store=isolated_catalog)
            snapshot = session.refresh_usage_snapshot()
            assert snapshot.active_model_name == second
            assert snapshot.provider_effort == "none"
            events = [event async for event in session.invoke(text="run complete-89 again")]
            assert [event.content for event in events if event.kind == "run_completed"] == ["complete-89"]
            snapshot = session.refresh_usage_snapshot()
            assert snapshot.active_model_name == second
            assert snapshot.provider_effort == "none"
            assert session.resolve_effective_reasoning(model_name=first).provider_effort == "low"

    terra_requests = [request for request in requests if json.loads(request.content)["model"] == second]
    assert len(terra_requests) == 2
    for request in terra_requests:
        _assert_platform_terra_off(request=request)
    assert not any(str(request.url) == _CODEX_URL for request in requests)
    _assert_no_secret_leak(text=session.usage_snapshot().model_dump_json())
    _assert_no_secret_leak(text=caplog.text)
