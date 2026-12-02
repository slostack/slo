"""Bridge capacity defaults flow through catalog, context display and compaction."""

from pathlib import Path

import pytest

from config.ai_model_config import defaults_for_model
from src.agents.model_catalog.seed import SeedModelCatalog
from src.agents.model_catalog.service import ModelCatalogService
from src.agents.slo_agent.compaction.compaction_checker import CompactionChecker
from src.agents.slo_agent.compaction.context_window import ContextWindowSnapshotService
from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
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
}
"""Independent oracle from Anthropic's context-window documentation, not version inference."""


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


def test_bridge_capacity_does_not_change_direct_anthropic_defaults() -> None:
    """This bridge-only correction does not mutate direct-provider seed profiles."""
    snapshot = SeedModelCatalog.load()
    assert defaults_for_model(model_name="claude-opus-4-8", snapshot=snapshot)["context_window"] == 200_000
    assert (
        defaults_for_model(model_name="claude-opus-4-8-1m-context", snapshot=snapshot)["context_window"]
        == 1_000_000
    )
