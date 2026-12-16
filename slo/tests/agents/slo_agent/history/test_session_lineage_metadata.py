"""Persisted lineage of a session: ``parent_session_id`` and ``session_role`` in ``session.json`` (113.a.2.12 §3).

Real filesystem stores under a temp history root. The fields are written once, when the metadata is first
created, and a resume keeps them. ``session.json`` files written before this change carry neither field and
must still load.
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.history.dao import SidebarSessionDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.history.tree_store import TreeBasedFilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession


class TestLineageFieldsRoundTrip:
    """The lineage written at creation is what a reader gets back from ``session.json``."""

    async def test_sub_agent_parent_and_role_round_trip_through_session_json(self, tmp_path: Path) -> None:
        """A sub-agent's parent and role are written to ``session.json`` under their contract names."""
        history_root: Path = tmp_path / "history"
        history_store = FilesystemSessionHistoryStore(root=history_root)
        session_id: str = str(uuid4())
        parent_session_id: str = str(uuid4())

        await history_store.ensure_session(
            session_id=session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=parent_session_id,
            session_role="sub_agent",
        )

        metadata = await history_store.read_metadata(session_id=session_id)
        raw: dict = json.loads((history_root / session_id / "session.json").read_text(encoding="utf-8"))
        assert metadata.parent_session_id == parent_session_id
        assert metadata.session_role == "sub_agent"
        assert raw["parent_session_id"] == parent_session_id
        assert raw["session_role"] == "sub_agent"

    async def test_session_created_without_a_parent_is_primary_with_no_parent(self, tmp_path: Path) -> None:
        """A session created with no lineage argument is recorded as a primary session without a parent."""
        history_store = FilesystemSessionHistoryStore(root=tmp_path / "history")
        session_id: str = str(uuid4())

        await history_store.ensure_session(session_id=session_id, workdir=tmp_path, model_name="model-x")

        metadata = await history_store.read_metadata(session_id=session_id)
        assert metadata.session_role == "primary"
        assert metadata.parent_session_id is None

    async def test_session_json_written_before_lineage_still_loads_with_lineage_absent(
        self, tmp_path: Path
    ) -> None:
        """A pre-113.a.2.12 ``session.json`` (no lineage keys) loads; both fields read as absent."""
        history_root: Path = tmp_path / "history"
        session_id: str = str(uuid4())
        session_dir: Path = history_root / session_id
        session_dir.mkdir(parents=True)
        legacy_payload: dict = {
            "schema_version": 1,
            "session_id": session_id,
            "workdir": str(tmp_path),
            "model_name": "model-x",
            "topic_name": "Legacy topic",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "latest_sequence": 0,
        }
        (session_dir / "session.json").write_text(json.dumps(legacy_payload), encoding="utf-8")

        metadata = await FilesystemSessionHistoryStore(root=history_root).read_metadata(session_id=session_id)

        assert metadata.topic_name == "Legacy topic"
        assert metadata.parent_session_id is None
        assert metadata.session_role is None

    async def test_resume_keeps_the_lineage_written_at_creation(self, tmp_path: Path) -> None:
        """A second ``ensure_session`` for an existing session returns the stored lineage, not the new arguments."""
        history_store = FilesystemSessionHistoryStore(root=tmp_path / "history")
        session_id: str = str(uuid4())
        original_parent_session_id: str = str(uuid4())
        await history_store.ensure_session(
            session_id=session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=original_parent_session_id,
            session_role="sub_agent",
        )

        resumed = await history_store.ensure_session(
            session_id=session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=str(uuid4()),
            session_role="headless",
        )

        stored = await history_store.read_metadata(session_id=session_id)
        assert (stored.parent_session_id, stored.session_role) == (original_parent_session_id, "sub_agent")
        assert (resumed.parent_session_id, resumed.session_role) == (original_parent_session_id, "sub_agent")

    async def test_topic_update_keeps_the_lineage_fields(self, tmp_path: Path) -> None:
        """A later metadata update (the generated topic) rewrites the file without losing the lineage."""
        history_store = FilesystemSessionHistoryStore(root=tmp_path / "history")
        session_id: str = str(uuid4())
        parent_session_id: str = str(uuid4())
        await history_store.ensure_session(
            session_id=session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=parent_session_id,
            session_role="headless",
        )

        await history_store.update_session_metadata(session_id=session_id, topic_name="Some topic")

        metadata = await history_store.read_metadata(session_id=session_id)
        assert metadata.topic_name == "Some topic"
        assert (metadata.parent_session_id, metadata.session_role) == (parent_session_id, "headless")

    async def test_tree_store_persists_the_lineage_on_creation(self, tmp_path: Path) -> None:
        """The tree store, the default history store of a session, passes the lineage through to disk."""
        history_store = TreeBasedFilesystemSessionHistoryStore(root=tmp_path / "history")
        session_id: str = str(uuid4())
        parent_session_id: str = str(uuid4())

        await history_store.ensure_session(
            session_id=session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=parent_session_id,
            session_role="headless",
        )

        metadata = await history_store.read_metadata(session_id=session_id)
        assert (metadata.parent_session_id, metadata.session_role) == (parent_session_id, "headless")


class TestInteractiveSessionIsRecordedAsPrimary:
    """A TUI or session-host session takes the config default, which is a primary session with no parent."""

    async def test_session_built_from_default_config_records_primary_at_first_ensure(
        self, tmp_path: Path
    ) -> None:
        """The session service persists ``primary`` with no parent when no lineage was configured."""
        history_store = FilesystemSessionHistoryStore(root=tmp_path / "history")
        session_id: str = str(uuid4())
        config: SessionConfigDAO = SessionConfigDAO(
            workdir=tmp_path,
            enable_history=True,
            history_root=tmp_path / "history",
            session_id=session_id,
        )
        session: SloAgentSession = SloAgentSession(
            workdir=tmp_path,
            session_id=session_id,
            config=config,
            agent=SloAgent(
                llm=FauxChatModel(responses=[AIMessage(content="unused")]),
                cwd=str(tmp_path),
                tools=[],
            ),
            history_store=history_store,
            enable_history=True,
        )

        await session.ensure_history_session()

        metadata = await history_store.read_metadata(session_id=session_id)
        assert metadata.session_role == "primary"
        assert metadata.parent_session_id is None


SidebarStores = FilesystemSessionHistoryStore | TreeBasedFilesystemSessionHistoryStore


async def _sidebar(*, store: SidebarStores, tmp_path: Path, parent_session_id: str) -> str:
    """Create one open sidebar record under ``parent_session_id`` and return its session ID."""
    session_id: str = str(uuid4())
    await store.ensure_session(
        session_id=session_id,
        workdir=tmp_path,
        model_name="model-x",
        parent_session_id=parent_session_id,
        session_role="sub_agent",
        sidebar=SidebarSessionDAO(sidebar_subject="Why?", reasoning_level="off"),
    )
    return session_id


@pytest.mark.parametrize(
    "store_class", [FilesystemSessionHistoryStore, TreeBasedFilesystemSessionHistoryStore]
)
async def test_list_sidebar_sessions_matches_the_parent_exactly_and_never_writes(
    tmp_path: Path, store_class: type[SidebarStores]
) -> None:
    """118.a.2 Change 1: only this exact parent's valid sidebars are listed; the listing writes nothing."""
    store: SidebarStores = store_class(root=tmp_path / "history")
    parent: str = str(uuid4())
    first: str = await _sidebar(store=store, tmp_path=tmp_path, parent_session_id=parent)
    await _sidebar(store=store, tmp_path=tmp_path, parent_session_id=parent.upper())
    await _sidebar(store=store, tmp_path=tmp_path, parent_session_id=str(uuid4()))
    await store.ensure_session(
        session_id=str(uuid4()),
        workdir=tmp_path,
        model_name="m",
        parent_session_id=parent,
        session_role="sub_agent",
    )
    malformed: str = await _sidebar(store=store, tmp_path=tmp_path, parent_session_id=parent)
    malformed_path: Path = tmp_path / "history" / malformed / "session.json"
    payload: dict[str, object] = json.loads(malformed_path.read_text(encoding="utf-8"))
    malformed_path.write_text(json.dumps({**payload, "sidebar": {"status": "unknown"}}), encoding="utf-8")
    before: dict[Path, bytes] = {
        path: path.read_bytes() for path in (tmp_path / "history").rglob("*") if path.is_file()
    }

    listed = await store.list_sidebar_sessions(parent_session_id=parent)

    assert [metadata.session_id for metadata in listed] == [first]
    after: dict[Path, bytes] = {
        path: path.read_bytes() for path in (tmp_path / "history").rglob("*") if path.is_file()
    }
    assert after == before


@pytest.mark.parametrize(
    "store_class", [FilesystemSessionHistoryStore, TreeBasedFilesystemSessionHistoryStore]
)
async def test_finalize_sidebar_session_moves_open_to_one_terminal_status(
    tmp_path: Path, store_class: type[SidebarStores]
) -> None:
    """118.a.2 Change 1: open -> completed|failed once; the same status repeats as a no-op; others are refused."""
    store: SidebarStores = store_class(root=tmp_path / "history")
    parent: str = str(uuid4())
    completed: str = await _sidebar(store=store, tmp_path=tmp_path, parent_session_id=parent)
    failed: str = await _sidebar(store=store, tmp_path=tmp_path, parent_session_id=parent)

    stored = await store.finalize_sidebar_session(
        session_id=completed, parent_session_id=parent, status="completed"
    )
    repeated_bytes: bytes = (tmp_path / "history" / completed / "session.json").read_bytes()
    repeated = await store.finalize_sidebar_session(
        session_id=completed, parent_session_id=parent, status="completed"
    )
    ended = await store.finalize_sidebar_session(session_id=failed, parent_session_id=parent, status="failed")

    assert stored.sidebar is not None and stored.sidebar.status == "completed"
    assert repeated == stored
    assert (tmp_path / "history" / completed / "session.json").read_bytes() == repeated_bytes
    assert ended.sidebar is not None and ended.sidebar.status == "failed"
    with pytest.raises(ValueError):
        await store.finalize_sidebar_session(session_id=completed, parent_session_id=parent, status="failed")
    with pytest.raises(ValueError):
        await store.finalize_sidebar_session(
            session_id=failed, parent_session_id=str(uuid4()), status="failed"
        )
    reread = await store.read_metadata(session_id=completed)
    assert reread.sidebar is not None and reread.sidebar.status == "completed"
