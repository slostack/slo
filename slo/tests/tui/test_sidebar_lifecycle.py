"""Spec 118.a.2 A10: ending a sidebar seals first, then joins exactly the work the owner started.

The journey drives the real ``SloTUI`` and its mounted ``SidebarDiscussion`` over real
JSONL history. Only the model provider is doubled; gates are released before the app exits.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from src.agents.slo_agent.sessions.dao import SidebarRequestDAO
from src.tui.sidebar.discussion import SidebarDiscussion
from src.tui.sidebar.errors import SidebarAdmissionError
from src.tui.workflows.dao import WorkflowSessionKeyDAO
from tests.tui.test_sidebar_discussion import (
    SUBJECT,
    SidebarWorld,
    answer,
    gated,
    sidebar_world,
    terminal_and_started,
)


def _owner(*, world: SidebarWorld) -> SidebarDiscussion:
    """Return the mounted sidebar owner."""
    assert world.app._sidebar is not None
    return world.app._sidebar


def _start(*, world: SidebarWorld) -> WorkflowSessionKeyDAO:
    """Start a sidebar through the owner's public API."""
    return _owner(world=world).start_sidebar(sidebar_request=SidebarRequestDAO.parse(arguments=SUBJECT))


async def _wait_slot_free(*, world: SidebarWorld) -> None:
    """Wait until the owner lists no sidebar, which is exactly when its finalizer has joined."""
    await world.wait(
        description="sidebar finalized and slot free",
        predicate=lambda: not any(
            row.status in {"running", "ending"} for row in _owner(world=world).sidebar_rows()
        ),
    )


async def test_sidebar_end_joins_exact_owned_work(tmp_path: Path) -> None:
    """Escape seals first: no model call after it, no new ask, one terminal event, a stored ``completed``."""
    stream_release: asyncio.Event = asyncio.Event()
    held = gated(content="Held answer.", release=stream_release)
    quick = answer(content="Last chunk answer.")
    async with sidebar_world(tmp_path=tmp_path, models=[held, quick]) as world:
        owner: SidebarDiscussion = _owner(world=world)

        # 1. Sealed in the same synchronous turn as the start: setup never runs, so no file and no model call.
        key: WorkflowSessionKeyDAO = _start(world=world)
        owner.end_sidebar(key=key)
        await _wait_slot_free(world=world)
        assert world.sidebar_ids() == []
        assert len(held.provider_calls) == 0 and len(held.queue) == 1

        # 2. Escape mid-stream: the ended sidebar takes no new ask, the abort settles the held turn.
        key = _start(world=world)
        await world.wait(description="stream held", predicate=lambda: len(held.provider_calls) == 1)
        (held_id,) = world.sidebar_ids()
        owner.end_sidebar(key=key)
        with pytest.raises(SidebarAdmissionError) as late_ask:
            owner.submit_sidebar_prompt(key=key, text="too late")
        assert late_ask.value.reason == "stale_binding"
        assert [row.status for row in owner.sidebar_rows()] == ["ending"]
        with pytest.raises(SidebarAdmissionError) as second_start:
            _start(world=world)
        assert second_start.value.reason == "busy"
        stream_release.set()
        await _wait_slot_free(world=world)
        assert len(held.provider_calls) == 1
        terminal, started = terminal_and_started(world=world, session_id=held_id)
        assert terminal == started == 1
        assert world.sidebar_record(sidebar_id=held_id)["sidebar"]["status"] == "completed"  # type: ignore[index]

        # 3. Escape right after the last chunk is stored: the stored terminal state stands.
        key = _start(world=world)
        await world.wait(
            description="last chunk stored",
            predicate=lambda: any(
                terminal_and_started(world=world, session_id=identifier) == (1, 1)
                for identifier in world.sidebar_ids()
                if identifier != held_id
            ),
        )
        (quick_id,) = (identifier for identifier in world.sidebar_ids() if identifier != held_id)
        owner.end_sidebar(key=key)
        await _wait_slot_free(world=world)
        assert terminal_and_started(world=world, session_id=quick_id) == (1, 1)
        assert world.sidebar_record(sidebar_id=quick_id)["sidebar"]["status"] == "completed"  # type: ignore[index]
        await owner.close()
