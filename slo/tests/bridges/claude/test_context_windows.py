"""Bridge capacity defaults flow through catalog, context display and compaction."""

from pathlib import Path

import pytest

from config.ai_model_config import defaults_for_model
from src.agents.model_catalog.seed import SeedModelCatalog
from src.agents.model_catalog.service import ModelCatalogService
from src.agents.slo_agent.compaction.compaction_checker import CompactionChecker
from src.agents.slo_agent.compaction.context_window import (
    ContextWindowSnapshotDAO,
    ContextWindowSnapshotService,
)
from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.bridges.claude.routes import ClaudeBridgeRoute

DOCUMENTED_CONTEXT_WINDOWS: dict[str, int] = {
    "claude-bridge:claude-opus-4-8": 1_000_000,
    "claude-bridge:claude-opus-5-5": 1_000_000,
    "claude-bridge:claude-sonnet-4-6": 1_000_000,
    "claude-bridge:claude-sonnet-5-5": 1_000_000,
    "claude-bridge:claude-haiku-5-5": 1_000_000,
    "claude-bridge:claude-haiku-4-5": 200_000,
    "claude-bridge:claude-fable": 1_000_000,
    "claude-bridge:claude-fable-5": 1_000_000,
    "claude-bridge:claude-fable-5-1": 1_000_000,
    "claude-bridge:claude-opus-5-6": 1_000_000,
    "claude-bridge:claude-sonnet-5-6": 1_000_000,
    "claude-bridge:claude-fable-5-2": 1_000_000,
    "claude-bridge:claude-mythos-5-1": 1_000_000,
    "claude-bridge:claude-mythos-5-2": 1_000_000,
    "claude-bridge:claude-opus-5": 1_000_000,
    "claude-bridge:claude-sonnet-5": 1_000_000,
}
"""Independent oracle from Anthropic's context-window documentation, not version inference.

The seven newest entries (claude-opus-5-6, claude-sonnet-5-6, claude-fable-5-2,
claude-mythos-5-1, claude-mythos-5-2, claude-opus-5 and claude-sonnet-5 at 1_000_000)
come from operator-supplied vendor evidence (claude-mythos-5-2:
https://platform.claude.com/docs/en/models/mythos-5-2/overview); the rest come from Anthropic's published
context-window documentation.
"""


@pytest.mark.parametrize("route", ClaudeBridgeRoute.model_names())
def test_bridge_catalog_uses_documented_capacity_or_conservative_fallback(route: str) -> None:
    """Generated unverified names must not inherit a newer model's larger capacity."""
    expected: int = DOCUMENTED_CONTEXT_WINDOWS.get(route, 200_000)
    snapshot = SeedModelCatalog.load()
    entry = ModelCatalogService.entry_for_model(model_name=route, snapshot=snapshot)
    assert entry.runtime_profile.context_window == expected
    assert defaults_for_model(model_name=route, snapshot=snapshot)["context_window"] == expected
    assert (
        ContextWindowSnapshotService.without_history(
            model_name=route, snapshot=snapshot
        ).context_window_tokens
        == expected
    )
    assert entry.runtime_profile.max_tokens == 4096
    assert entry.runtime_profile.requests_per_minute == 60
    assert route not in snapshot.entries


@pytest.mark.parametrize(
    ("route", "capacity", "threshold"),
    [
        ("claude-bridge:claude-opus-5-5", 1_000_000, 700_000),
        ("claude-bridge:claude-opus-5-6", 1_000_000, 700_000),
        ("claude-bridge:claude-haiku-4-5", 200_000, 140_000),
        ("claude-bridge:claude-opus-5-4", 200_000, 140_000),
    ],
)
async def test_persisted_bridge_history_uses_capacity_for_display_and_compaction(
    tmp_path: Path, route: str, capacity: int, threshold: int
) -> None:
    """The same routed capacity drives the visible estimate and exact auto-compaction boundary."""
    store = FilesystemSessionHistoryStore(root=tmp_path / "history")
    await store.ensure_session(session_id="bridge-context", workdir=tmp_path, model_name=route)
    event_specs: list[tuple[HistoryEventKind, int]] = [("user_message", threshold - 1), ("run_completed", 0)]
    for sequence, (kind, tokens) in enumerate(event_specs, start=1):
        await store.append_event(
            event=SessionHistoryEventDAO(
                session_id="bridge-context",
                turn_id="complete",
                sequence=sequence,
                kind=kind,
                payload=SessionHistoryEventPayloadDAO(content="history", token_usage=tokens),
            )
        )
    events = await store.load_events(session_id="bridge-context")
    snapshot = ContextWindowSnapshotService.build(events=events, model_name=route)
    assert snapshot.model_name == route
    assert snapshot.context_window_tokens == capacity
    assert snapshot.estimated_used_tokens == threshold - 1
    assert snapshot.available_tokens == capacity - threshold + 1
    assert snapshot.consumed_percent == pytest.approx((threshold - 1) / capacity * 100)
    assert not await CompactionChecker.should_compact(events=events, model_name=route)
    await store.append_event(
        event=SessionHistoryEventDAO(
            session_id="bridge-context",
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(content="next", token_usage=1),
        )
    )
    events = await store.load_events(session_id="bridge-context")
    assert await CompactionChecker.should_compact(events=events, model_name=route)


async def test_reopened_direct_fable_uses_pinned_window(tmp_path: Path) -> None:
    """Keep direct Fable's stored-history compaction boundary separate from native windows.

    Args:
        tmp_path (Path): Pytest-owned directory for the persisted session history.
    """
    model_name: str = "claude-fable"
    session_id: str = "direct-fable-context"
    pinned_window_tokens: int = 1_000_000
    compaction_boundary_tokens: int = int(pinned_window_tokens * 0.70)
    assert compaction_boundary_tokens == 700_000
    below_threshold_tokens: int = compaction_boundary_tokens - 1
    history_root: Path = (tmp_path / "history").resolve()
    assert history_root.is_relative_to(tmp_path.resolve())
    store = FilesystemSessionHistoryStore(root=history_root)
    await store.ensure_session(session_id=session_id, workdir=tmp_path, model_name=model_name)
    event_specs: list[tuple[HistoryEventKind, int]] = [
        ("user_message", below_threshold_tokens),
        ("run_completed", 0),
    ]
    for kind, tokens in event_specs:
        await store.append_event(
            event=SessionHistoryEventDAO(
                session_id=session_id,
                turn_id="completed-turn",
                kind=kind,
                payload=SessionHistoryEventPayloadDAO(content="history", token_usage=tokens),
            )
        )

    reopened_store = FilesystemSessionHistoryStore(root=history_root)
    session = SloAgentSession(
        workdir=tmp_path,
        session_id=session_id,
        config=SessionConfigDAO(workdir=tmp_path, model_name=model_name),
        history_store=reopened_store,
        enable_history=True,
        catalog_snapshot=SeedModelCatalog.load(),
    )
    snapshot: ContextWindowSnapshotDAO = await session.context_window_snapshot()
    assert snapshot.model_name == model_name
    assert snapshot.context_window_tokens == pinned_window_tokens
    assert snapshot.estimate_available
    assert snapshot.estimated_used_tokens == below_threshold_tokens

    catalog = session.catalog_snapshot
    assert catalog is not None
    events: list[SessionHistoryEventDAO] = await reopened_store.load_events(session_id=session_id)
    assert not await CompactionChecker.should_compact(
        events=events, model_name=session.routed_model_name, snapshot=catalog
    )
    await reopened_store.append_event(
        event=SessionHistoryEventDAO(
            session_id=session_id,
            kind="user_message",
            payload=SessionHistoryEventPayloadDAO(content="next", token_usage=1),
        )
    )
    events = await reopened_store.load_events(session_id=session_id)
    assert sum(event.payload.token_usage or 0 for event in events) == compaction_boundary_tokens
    assert await CompactionChecker.should_compact(
        events=events, model_name=session.routed_model_name, snapshot=catalog
    )

    for route in (
        "claude-bridge:claude-fable",
        "claude-bridge:claude-fable-5",
        "claude-bridge:claude-fable-5-1",
    ):
        native_snapshot: ContextWindowSnapshotDAO = ContextWindowSnapshotService.without_history(
            model_name=route, snapshot=catalog
        )
        assert native_snapshot.context_window_tokens == 1_000_000, route


OPERATOR_EVIDENCED_NATIVE_MODEL_IDS: dict[str, str] = {
    "claude-bridge:claude-opus-5-6": "claude-opus-5-6",
    "claude-bridge:claude-sonnet-5-6": "claude-sonnet-5-6",
    "claude-bridge:claude-fable-5-2": "claude-fable-5-2",
    "claude-bridge:claude-mythos-5-1": "claude-mythos-5-1",
    "claude-bridge:claude-mythos-5-2": "claude-mythos-5-2",
    "claude-bridge:claude-opus-5": "claude-opus-5",
    "claude-bridge:claude-sonnet-5": "claude-sonnet-5",
}
"""Seven new routes whose 1M windows rest on operator-supplied vendor evidence."""


@pytest.mark.parametrize(
    ("route", "native_model_id"), OPERATOR_EVIDENCED_NATIVE_MODEL_IDS.items()
)
def test_operator_evidenced_routes_project_one_million_token_window(
    route: str, native_model_id: str
) -> None:
    """Each new route resolves to its identical native id at 1_000_000 tokens everywhere.

    Parametrized from a literal oracle rather than ``ClaudeBridgeRoute.model_names()``,
    so a route dropped from the production table fails here instead of vanishing.

    Args:
        route (str): Qualified bridge route under test.
        native_model_id (str): Native model id the route must map to unchanged.
    """
    snapshot = SeedModelCatalog.load()
    entry = ModelCatalogService.entry_for_model(model_name=route, snapshot=snapshot)
    assert entry.runtime_profile.context_window == 1_000_000
    assert defaults_for_model(model_name=route, snapshot=snapshot)["context_window"] == 1_000_000
    assert (
        ContextWindowSnapshotService.without_history(
            model_name=route, snapshot=snapshot
        ).context_window_tokens
        == 1_000_000
    )
    assert ClaudeBridgeRoute.CONTEXT_WINDOWS_BY_NATIVE_MODEL[native_model_id] == 1_000_000


def test_existing_native_windows_and_generated_fallback_stay_unchanged() -> None:
    """Adding new windows must not shift any existing native id or fallback projection."""
    expected_native_windows: dict[str, int] = {
        "claude-opus-4-8": 1_000_000,
        "claude-opus-5-5": 1_000_000,
        "claude-sonnet-4-6": 1_000_000,
        "claude-sonnet-5-5": 1_000_000,
        "claude-haiku-5-5": 1_000_000,
        "claude-fable-5": 1_000_000,
        "claude-fable-5-1": 1_000_000,
        "claude-haiku-4-5": 200_000,
    }
    windows = ClaudeBridgeRoute.CONTEXT_WINDOWS_BY_NATIVE_MODEL
    for native_model_id, expected_window in expected_native_windows.items():
        assert windows[native_model_id] == expected_window, native_model_id

    snapshot = SeedModelCatalog.load()
    for route in ("claude-bridge:claude-opus-5-0", "claude-bridge:claude-sonnet-5-0"):
        entry = ModelCatalogService.entry_for_model(model_name=route, snapshot=snapshot)
        assert entry.runtime_profile.context_window == 200_000, route
        assert defaults_for_model(model_name=route, snapshot=snapshot)["context_window"] == 200_000
        assert (
            ContextWindowSnapshotService.without_history(
                model_name=route, snapshot=snapshot
            ).context_window_tokens
            == 200_000
        )


def test_bridge_capacity_does_not_change_direct_anthropic_defaults() -> None:
    """This bridge-only correction does not mutate direct-provider seed profiles."""
    snapshot = SeedModelCatalog.load()
    assert defaults_for_model(model_name="claude-opus-4-8", snapshot=snapshot)["context_window"] == 200_000
    assert (
        defaults_for_model(model_name="claude-opus-4-8-1m-context", snapshot=snapshot)["context_window"]
        == 1_000_000
    )
