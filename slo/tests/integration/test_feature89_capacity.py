"""Real capacity and manual summary transaction acceptance for direct GPT-6."""

import json
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import httpx
import pytest

from src.agents.base import LLMFactory
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.compaction.compaction_checker import CompactionChecker
from src.agents.slo_agent.compaction.constants import RESERVED_TOKEN_LIMIT
from src.agents.slo_agent.compaction.context_window import ContextWindowSnapshotService
from src.agents.slo_agent.history.dao import (
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_store import CredentialStore
from tests.agents.providers.feature89_responses import answer_frames
from tests.agents.slo_agent.test_session_manual_compaction import _viable_events
from tests.conftest import isolated_catalog


@pytest.mark.parametrize(
    "model_name",
    ["gpt-6-luna", "gpt-6.1-sol", "gpt-6-sol", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra"],
)
@pytest.mark.parametrize("oauth", [False, True])
async def test_gpt6_summary_uses_reserved_cap_and_total_context(
    isolated_catalog: CredentialStore, tmp_path: Path, model_name: str, oauth: bool
) -> None:
    """Compact actual history once using real Platform SDK and verify its wire cap."""
    root = tmp_path.resolve()
    assert isolated_catalog.path.resolve().is_relative_to(root)
    isolated_catalog.persist(
        cred=CredentialDAO(
            provider=ProviderName.OPENAI, auth_type=AuthType.API_KEY, access_token="fixture-capacity89"
        )
    )
    if oauth:
        from tests.agents.providers.test_openai_codex import _build_jwt, _oauth_cred

        token = _build_jwt(
            claims={"https://api.openai.com/auth": {"chatgpt_account_id": "fixture-summary89"}}
        )
        isolated_catalog.persist(cred=_oauth_cred(access_token=token))
    store = FilesystemSessionHistoryStore(root=root)
    await store.ensure_session(session_id="session", workdir=root, model_name=model_name)
    for event in _viable_events():
        await store.append_event(event=event)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Return one complete synthetic summary stream to the owning compacter."""
        requests.append(request)
        return httpx.Response(
            status_code=200,
            headers={"content-type": "text/event-stream"},
            content=answer_frames(model_name=model_name),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        chat = LLMFactory.create(model_name=model_name, reasoning_level="off", http_async_client=client).llm
        session = SloAgentSession(
            agent=SloAgent(llm=chat, model_name=model_name, cwd=str(root), tools=[]),
            workdir=root,
            session_id="session",
            history_store=store,
            enable_history=True,
        )
        with patch.object(store, "compact_to_boundary", wraps=store.compact_to_boundary) as transaction:
            result = await session.compact_context()
        assert result.status == "compacted"
        transaction.assert_awaited_once()
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    assert str(requests[0].url) == (
        "https://chatgpt.com/backend-api/codex/responses" if oauth else "https://api.openai.com/v1/responses"
    )
    if oauth:
        assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(body)
        assert body["instructions"]
    else:
        assert body["max_output_tokens"] == RESERVED_TOKEN_LIMIT != 128000
        assert "instructions" not in body
    events = await store.load_events(session_id="session")
    assert [event.payload.content for event in events if event.kind == "compaction_summary"] == [
        "complete-89"
    ]
    capacity = ContextWindowSnapshotService.build(events=events, model_name=model_name)
    assert capacity.context_window_tokens == 1050000
    assert capacity.available_tokens == 1050000 - capacity.estimated_used_tokens


async def _persisted_events(
    *,
    store: FilesystemSessionHistoryStore,
    root: Path,
    model_name: str,
    token_usage: int,
    case: str = "base",
) -> list[SessionHistoryEventDAO]:
    """Persist one ``user_message`` carrying ``token_usage`` and read it back from disk.

    Each token value gets its own session so the checker only ever sees what
    ``load_events`` returns for that value: ``ensure_session`` → ``append_event``
    → ``load_events``.

    Args:
        store (FilesystemSessionHistoryStore): Real store rooted under ``tmp_path``.
        root (Path): Resolved workdir recorded in the session metadata.
        model_name (str): Model recorded on the session.
        token_usage (int): Token total stored on the single persisted event.
        case (str): Disambiguates sessions when two cases share a model and token value.

    Returns:
        list[SessionHistoryEventDAO]: Events reloaded from the session's history file.
    """
    session_id = f"capacity-{case}-{model_name}-{token_usage}"
    await store.ensure_session(session_id=session_id, workdir=root, model_name=model_name)
    await store.append_event(
        event=SessionHistoryEventDAO(
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(content="x", token_usage=token_usage),
        )
    )
    return await store.load_events(session_id=session_id)


@pytest.mark.parametrize(
    "model_name, window, threshold",
    [
        ("kimi-k3", 1_048_576, 471_859),
        ("kimi-for-coding", 262_144, 183_500),
        ("kimi-for-coding-highspeed", 262_144, 183_500),
        ("gpt-5.4", 1_050_000, 735_000),
        ("gpt-6.2-astra", 1_050_000, 735_000),
        ("gpt-6.2-sol", 1_050_000, 735_000),
        ("gpt-6.1-terra", 1_050_000, 735_000),
    ],
)
async def test_catalog_window_sets_automatic_compaction_boundary(
    tmp_path: Path, model_name: str, window: int, threshold: int
) -> None:
    """Automatic compaction fires at the catalog fraction over real persisted history.

    Kimi K3 alone triggers at 45% of its corrected 1,048,576-token window; every
    other model keeps the default 70% rule (117.a.1 A4). Every ``should_compact``
    decision reads events reloaded from the real history store.
    """
    from src.agents.model_catalog.dao import ModelCatalogOverrideDAO, ModelCatalogSnapshotDAO
    from src.agents.model_catalog.discovery import ModelCatalogOverrideService
    from src.agents.model_catalog.seed import SeedModelCatalog

    root = tmp_path.resolve()
    seed = SeedModelCatalog.load()
    store = FilesystemSessionHistoryStore(root=root)

    async def decide(
        *,
        tokens: int,
        checked_model_name: str,
        snapshot: ModelCatalogSnapshotDAO,
        context_window: Optional[int] = None,
    ) -> bool:
        """Persist ``tokens``, reload them, and ask the checker about the reloaded events."""
        events = await _persisted_events(
            store=store, root=root, model_name=checked_model_name, token_usage=tokens, case=model_name
        )
        return await CompactionChecker.should_compact(
            events=events, model_name=checked_model_name, context_window=context_window, snapshot=snapshot
        )

    at_threshold = await _persisted_events(
        store=store, root=root, model_name=model_name, token_usage=threshold
    )
    below_threshold = await _persisted_events(
        store=store, root=root, model_name=model_name, token_usage=threshold - 1
    )
    capacity = ContextWindowSnapshotService.build(events=at_threshold, model_name=model_name, snapshot=seed)
    assert capacity.context_window_tokens == window
    # No explicit window: the catalog capacity and the canonical-model fraction decide.
    assert await CompactionChecker.should_compact(events=at_threshold, model_name=model_name, snapshot=seed)
    assert not await CompactionChecker.should_compact(
        events=below_threshold, model_name=model_name, snapshot=seed
    )

    if model_name != "kimi-k3":
        return

    # An explicit window overrides capacity only, never the K3 45% fraction.
    override_threshold = int(500_000 * 0.45)
    explicit = [
        await decide(tokens=tokens, checked_model_name=model_name, context_window=500_000, snapshot=seed)
        for tokens in (override_threshold, override_threshold - 1)
    ]
    assert explicit == [True, False]

    # The pinned snapshot decides the window: K3's overridden window still compacts at 45%.
    pinned = ModelCatalogOverrideService.apply_overrides(
        snapshot=seed,
        overrides=[
            ModelCatalogOverrideDAO(
                model_name="kimi-k3",
                runtime_profile=seed.entries["kimi-k3"].runtime_profile.model_copy(
                    update={"context_window": 300_000}
                ),
            )
        ],
    )
    pinned_threshold = int(300_000 * 0.45)
    pinned_results = [
        await decide(tokens=tokens, checked_model_name=model_name, snapshot=pinned)
        for tokens in (pinned_threshold, pinned_threshold - 1)
    ]
    assert pinned_results == [True, False]

    # An unknown model keeps the default 70% rule against its fallback window.
    unknown_threshold = int(200_000 * 0.70)
    unknown_results = [
        await decide(tokens=tokens, checked_model_name="kimi-k3-preview-unlisted", snapshot=seed)
        for tokens in (unknown_threshold, unknown_threshold - 1)
    ]
    assert unknown_results == [True, False]


@pytest.mark.parametrize("model_name", ["gpt-6-luna", "gpt-6.1-sol", "gpt-6-sol"])
async def test_gpt6_large_estimate_is_advisory(
    isolated_catalog: CredentialStore, tmp_path: Path, model_name: str
) -> None:
    """An actual 500001-token estimate crosses the hint but still invokes the Faux graph."""
    from langchain_core.messages import AIMessage
    from src.agents.providers.faux import FauxChatModel
    from src.agents.slo_agent.sessions.dao import SessionConfigDAO
    from src.agents.slo_agent.sessions.service import _RATE_LIMIT_OUTPUT_ESTIMATE_TOKENS

    root = tmp_path.resolve()
    session = SloAgentSession(
        agent=SloAgent(
            llm=FauxChatModel(responses=[AIMessage(content="admitted89")]),
            model_name=model_name,
            cwd=str(root),
            tools=[],
        ),
        config=SessionConfigDAO(workdir=root, model_name=model_name, enable_history=False),
        workdir=root,
        session_id="advisory89",
        enable_history=False,
    )
    text = "x" * ((500001 - _RATE_LIMIT_OUTPUT_ESTIMATE_TOKENS) * 4)
    assert session._estimated_request_tokens(text=text) == 500001
    events = [event async for event in session.invoke(text=text)]
    assert [event.content for event in events if event.kind == "run_completed"] == ["admitted89"]
    bypasses = [event for event in events if event.kind == "preflight_bypassed"]
    assert len(bypasses) == 1
    assert bypasses[0].metadata["estimated_tokens"] == 500001
    assert not any(event.kind in {"run_failed", "run_retrying"} for event in events)
