"""Tests for ``TreeBasedFilesystemSessionHistoryStore`` (sub-spec 01.a.4)."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.dao import (
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
    SessionHistoryMetadataDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.history.store_protocol import SessionHistoryStoreProtocol
from src.agents.slo_agent.history.tree_store import TreeBasedFilesystemSessionHistoryStore

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session_id() -> str:
    return str(uuid4())


def _make_event(
    *,
    session_id: str,
    kind: str = "user_message",
    content: str = "hello",
) -> SessionHistoryEventDAO:
    """Build a minimal event for testing.

    Args:
        session_id (str): Owning session.
        kind (str): Event kind.
        content (str): Payload content.

    Returns:
        SessionHistoryEventDAO: A test event.
    """
    return SessionHistoryEventDAO(
        session_id=session_id,
        kind=kind,  # type: ignore[arg-type]
        payload=SessionHistoryEventPayloadDAO(content=content),
    )


def _make_tool_call_event(*, session_id: str, tool_call_id: str) -> SessionHistoryEventDAO:
    """Build a tool_call event.

    Args:
        session_id (str): Owning session.
        tool_call_id (str): Tool call identifier.

    Returns:
        SessionHistoryEventDAO: A tool_call test event.
    """
    return SessionHistoryEventDAO(
        session_id=session_id,
        kind="tool_call",
        payload=SessionHistoryEventPayloadDAO(tool_call_id=tool_call_id),
    )


def _make_tool_result_event(*, session_id: str, tool_call_id: str) -> SessionHistoryEventDAO:
    """Build a tool_result event.

    Args:
        session_id (str): Owning session.
        tool_call_id (str): Tool call identifier to close.

    Returns:
        SessionHistoryEventDAO: A tool_result test event.
    """
    return SessionHistoryEventDAO(
        session_id=session_id,
        kind="tool_result",
        payload=SessionHistoryEventPayloadDAO(tool_call_id=tool_call_id),
    )


async def _ensured_store(*, tmp_path: Path) -> tuple[TreeBasedFilesystemSessionHistoryStore, str]:
    """Return a store with one ensured session.

    Args:
        tmp_path (Path): Pytest tmp_path fixture.

    Returns:
        tuple: (store, session_id)
    """
    store = TreeBasedFilesystemSessionHistoryStore(root=tmp_path)
    session_id = _make_session_id()
    await store.ensure_session(
        session_id=session_id,
        workdir=tmp_path,
        model_name="test-model",
    )
    return store, session_id


# ---------------------------------------------------------------------------
# Protocol conformance
# ---------------------------------------------------------------------------


class TestProtocolConformance:
    """Tree store satisfies ``SessionHistoryStoreProtocol``."""

    def test_satisfies_protocol(self, tmp_path: Path) -> None:
        store = TreeBasedFilesystemSessionHistoryStore(root=tmp_path)
        assert isinstance(store, SessionHistoryStoreProtocol)


# ---------------------------------------------------------------------------
# Entry-id / parent-entry-id threading
# ---------------------------------------------------------------------------


class TestTreeMetadata:
    """Tree metadata is threaded correctly into every appended event."""

    async def test_root_event_has_none_parent(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        event = _make_event(session_id=session_id)
        persisted = await store.append_event(event=event)
        assert persisted.payload.metadata["parent_entry_id"] is None

    async def test_entry_id_matches_event_id(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        event = _make_event(session_id=session_id)
        persisted = await store.append_event(event=event)
        assert persisted.payload.metadata["entry_id"] == persisted.event_id

    async def test_events_chain_parent_entry_ids(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        e1 = await store.append_event(event=_make_event(session_id=session_id, content="a"))
        e2 = await store.append_event(event=_make_event(session_id=session_id, content="b"))
        e3 = await store.append_event(event=_make_event(session_id=session_id, content="c"))

        events = await store.load_events(session_id=session_id)
        assert events[0].payload.metadata["parent_entry_id"] is None
        assert events[1].payload.metadata["parent_entry_id"] == e1.event_id
        assert events[2].payload.metadata["parent_entry_id"] == e2.event_id
        # Suppress unused-variable warnings; we loaded from disk to verify persistence.
        _ = e3

    async def test_tool_result_points_to_tool_call(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        tool_call_id = "call-abc"
        tc = await store.append_event(
            event=_make_tool_call_event(session_id=session_id, tool_call_id=tool_call_id)
        )
        tr = await store.append_event(
            event=_make_tool_result_event(session_id=session_id, tool_call_id=tool_call_id)
        )
        assert tr.payload.metadata["parent_entry_id"] == tc.event_id

    async def test_event_after_tool_result_points_to_tool_result(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        tool_call_id = "call-xyz"
        await store.append_event(
            event=_make_tool_call_event(session_id=session_id, tool_call_id=tool_call_id)
        )
        tr = await store.append_event(
            event=_make_tool_result_event(session_id=session_id, tool_call_id=tool_call_id)
        )
        next_event = await store.append_event(
            event=_make_event(session_id=session_id, kind="assistant_message", content="done")
        )
        assert next_event.payload.metadata["parent_entry_id"] == tr.event_id

    async def test_parallel_tool_calls_resolve_independently(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        tc1 = await store.append_event(
            event=_make_tool_call_event(session_id=session_id, tool_call_id="tc-1")
        )
        tc2 = await store.append_event(
            event=_make_tool_call_event(session_id=session_id, tool_call_id="tc-2")
        )
        tr1 = await store.append_event(
            event=_make_tool_result_event(session_id=session_id, tool_call_id="tc-1")
        )
        tr2 = await store.append_event(
            event=_make_tool_result_event(session_id=session_id, tool_call_id="tc-2")
        )
        assert tr1.payload.metadata["parent_entry_id"] == tc1.event_id
        assert tr2.payload.metadata["parent_entry_id"] == tc2.event_id

    async def test_append_compaction_summary_threads_parent(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        msg = await store.append_event(
            event=_make_event(session_id=session_id, kind="user_message", content="hi")
        )
        compaction = await store.append_compaction_summary(
            session_id=session_id,
            summary="The user said hi.",
            first_kept_entry_id="entry-kept",
            cut_point_entry_id="entry-cut",
            tokens_before=100,
            tokens_after=5,
        )
        assert compaction.payload.metadata["parent_entry_id"] == msg.event_id


# ---------------------------------------------------------------------------
# Backward compatibility
# ---------------------------------------------------------------------------


class TestBackwardCompatibility:
    """Events written by the tree store are readable by the flat store."""

    async def test_events_readable_by_flat_store(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        for i in range(3):
            await store.append_event(event=_make_event(session_id=session_id, content=f"msg-{i}"))

        flat = FilesystemSessionHistoryStore(root=tmp_path)
        events = await flat.load_events(session_id=session_id)
        assert len(events) == 3


# ---------------------------------------------------------------------------
# seed_last_entry_id
# ---------------------------------------------------------------------------


class TestSeedLastEntryId:
    """``seed_last_entry_id`` enables correct continuation after resume."""

    async def test_seed_last_entry_id_enables_continuation(self, tmp_path: Path) -> None:
        store, session_id = await _ensured_store(tmp_path=tmp_path)
        await store.append_event(event=_make_event(session_id=session_id, content="first"))
        events = await store.load_events(session_id=session_id)

        fresh_store = TreeBasedFilesystemSessionHistoryStore(root=tmp_path)
        fresh_store.seed_last_entry_id(entry_id=events[-1].event_id)

        next_event = await fresh_store.append_event(
            event=_make_event(session_id=session_id, content="second")
        )
        assert next_event.payload.metadata["parent_entry_id"] == events[-1].event_id


@pytest.mark.parametrize("cancel_write", [False, True])
@pytest.mark.parametrize("historical_replay", [False, True])
@pytest.mark.parametrize("reseed", [False, True])
async def test_settings_replay_preserves_latest_parent(
    tmp_path: Path, cancel_write: bool, historical_replay: bool, reseed: bool
) -> None:
    """Reconcile A's identity without moving the durable head back from B.

    A cancelled caller leaves the real filesystem worker held at metadata write.
    Retry joins that worker through the store lock; a reopened tree also recovers
    the latest persisted parent rather than treating the returned A as its head.
    """
    import asyncio
    import json
    import threading

    entered = threading.Event()
    release = threading.Event()
    held = False

    def write_metadata(*, path: Path, payload: str) -> None:
        """Hold A after its event is durable, using only test-owned files."""
        nonlocal held
        assert path.resolve().is_relative_to(tmp_path.resolve())
        if cancel_write and json.loads(payload)["latest_sequence"] == 1 and not held:
            held = True
            entered.set()
            assert release.wait(timeout=5)
        FilesystemSessionHistoryStore.write_metadata_file(path=path, payload=payload)

    flat = FilesystemSessionHistoryStore(root=tmp_path, metadata_writer=write_metadata)
    tree = TreeBasedFilesystemSessionHistoryStore(flat_store=flat)
    session_id = str(uuid4())
    await tree.ensure_session(session_id=session_id, workdir=tmp_path, model_name="test")
    original = SessionHistoryEventDAO(
        session_id=session_id,
        turn_id=str(uuid4()),
        kind="session_settings_changed",
        payload=SessionHistoryEventPayloadDAO(
            metadata={"request_id": "A", "previous_model_name": "old", "model_name": "new"}
        ),
    )
    task = asyncio.create_task(tree.append_event(event=original))
    try:
        if cancel_write:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
        else:
            await task
        release.set()
        # Read through the lock so the cancelled worker has finished before B.
        persisted_a = (await tree.load_events(session_id=session_id))[0]
        latest = persisted_a
        if historical_replay:
            latest = await tree.append_event(event=_make_event(session_id=session_id, content="B"))
        if reseed:
            tree = TreeBasedFilesystemSessionHistoryStore(root=tmp_path)
            tree.seed_last_entry_id(entry_id=latest.event_id)
        for replay_id in (str(uuid4()), original.event_id):
            replay = original.model_copy(update={"event_id": replay_id, "turn_id": str(uuid4())})
            reconciled = await tree.append_event(event=replay)
            assert reconciled == persisted_a
        following = await tree.append_event(event=_make_event(session_id=session_id, content="C"))
        events = await tree.load_events(session_id=session_id)
        assert len(events) == (3 if historical_replay else 2)
        assert [event.sequence for event in events] == list(range(1, len(events) + 1))
        assert events[0] == persisted_a
        assert following.payload.metadata["parent_entry_id"] == latest.event_id
        assert (await tree.read_metadata(session_id=session_id)).latest_sequence == len(events)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
