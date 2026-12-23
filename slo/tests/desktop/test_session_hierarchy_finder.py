"""``LiveSessionFinder`` reports each session's lineage (113.a.2.12 §3 legacy derivation, §3 helper DTO).

Real ``session.json`` files, real ``children/`` directories and real lease and participant rows over a temp
SLO home. A legacy session is written without the lineage fields, the way a session written before this
change sits on disk.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.sessions.dao import LocalSessionSummaryDAO
from src.desktop.sessions.finder import LiveSessionFinder
from tests.desktop.conftest import open_live_signals, register_session_metadata

NON_CANONICAL_SESSION_ID: str = "orch-named-session"


def build_finder(
    *,
    history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    gateway: ChannelGateway,
) -> LiveSessionFinder:
    """Build the real finder over the real stores, reading the real clock.

    Args:
        history_store (FilesystemSessionHistoryStore): Real history store.
        lease_store (SessionOwnershipLeaseStore): Real lease store.
        gateway (ChannelGateway): Open gateway holding the agent participants.

    Returns:
        LiveSessionFinder: Finder that reports every session's state and lineage.
    """
    return LiveSessionFinder(
        lease_store=lease_store,
        gateway=gateway,
        history_store=history_store,
        history_reader=SessionHistoryReader(history_store=history_store),
    )


def write_legacy_session_json(
    *, history_store: FilesystemSessionHistoryStore, session_id: str, workdir: Path
) -> None:
    """Write ``session.json`` the way a session written before 113.a.2.12 looks: no lineage keys.

    Args:
        history_store (FilesystemSessionHistoryStore): Store whose root receives the session directory.
        session_id (str): Canonical session id.
        workdir (Path): Workdir recorded in the metadata.
    """
    metadata: SessionHistoryMetadataDAO = SessionHistoryMetadataDAO(
        session_id=session_id,
        workdir=workdir,
        model_name="model-x",
    )
    payload: dict = metadata.model_dump(mode="json", exclude={"parent_session_id", "session_role"})
    session_dir: Path = history_store.root / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "session.json").write_text(json.dumps(payload), encoding="utf-8")


def make_children_directory(
    *, history_store: FilesystemSessionHistoryStore, parent_session_id: str, child_session_id: str
) -> None:
    """Create ``<history>/<parent>/children/<child>/``, the capture directory a pool writes for each child.

    Args:
        history_store (FilesystemSessionHistoryStore): Store whose root holds the orchestrator directory.
        parent_session_id (str): Orchestrator session id, used as the directory name.
        child_session_id (str): Child session id, used as the directory name.
    """
    (history_store.root / parent_session_id / "children" / child_session_id).mkdir(parents=True)


class TestLegacyChildrenDirectoryDerivation:
    """Sessions written before this change are nested by the ``children/`` directories of their orchestrator."""

    async def test_legacy_child_is_listed_under_its_orchestrator_as_sub_agent(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A legacy child found in its orchestrator's ``children/`` directory is a sub-agent of that orchestrator."""
        orchestrator_session_id: str = str(uuid4())
        child_session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=orchestrator_session_id, workdir=tmp_path
        )
        write_legacy_session_json(
            history_store=session_history_store, session_id=child_session_id, workdir=tmp_path
        )
        make_children_directory(
            history_store=session_history_store,
            parent_session_id=orchestrator_session_id,
            child_session_id=child_session_id,
        )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summaries: dict[str, LocalSessionSummaryDAO] = {
            summary.session_id: summary for summary in await finder.list_sessions()
        }

        assert (summaries[child_session_id].session_role, summaries[child_session_id].parent_session_id) == (
            "sub_agent",
            orchestrator_session_id,
        )
        assert (
            summaries[orchestrator_session_id].session_role,
            summaries[orchestrator_session_id].parent_session_id,
        ) == (
            "primary",
            None,
        )

    async def test_legacy_session_without_any_children_directory_is_a_primary_root(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A legacy session that no orchestrator owns is listed as a primary root with no parent."""
        session_id: str = str(uuid4())
        write_legacy_session_json(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summaries: list[LocalSessionSummaryDAO] = await finder.list_sessions()

        assert [(summary.session_role, summary.parent_session_id) for summary in summaries] == [
            ("primary", None)
        ]

    async def test_legacy_child_of_a_non_canonical_orchestrator_is_sub_agent_with_no_parent(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A child under a slug-named orchestrator keeps the sub-agent role, shows no parent and is still listed."""
        child_session_id: str = str(uuid4())
        write_legacy_session_json(
            history_store=session_history_store, session_id=child_session_id, workdir=tmp_path
        )
        make_children_directory(
            history_store=session_history_store,
            parent_session_id=NON_CANONICAL_SESSION_ID,
            child_session_id=child_session_id,
        )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summaries: list[LocalSessionSummaryDAO] = await finder.list_sessions()

        assert [(summary.session_role, summary.parent_session_id) for summary in summaries] == [
            ("sub_agent", None)
        ]


class TestStoredLineagePreferred:
    """Stored fields decide the lineage; the legacy directory index is only for sessions without a stored parent."""

    async def test_stored_parent_wins_over_the_children_directory_of_another_orchestrator(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A child stored under one parent but found in another orchestrator's directory shows the stored parent."""
        stored_parent_session_id: str = str(uuid4())
        directory_parent_session_id: str = str(uuid4())
        child_session_id: str = str(uuid4())
        await session_history_store.ensure_session(
            session_id=child_session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=stored_parent_session_id,
            session_role="sub_agent",
        )
        make_children_directory(
            history_store=session_history_store,
            parent_session_id=directory_parent_session_id,
            child_session_id=child_session_id,
        )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summaries: dict[str, LocalSessionSummaryDAO] = {
            summary.session_id: summary for summary in await finder.list_sessions()
        }

        assert (summaries[child_session_id].session_role, summaries[child_session_id].parent_session_id) == (
            "sub_agent",
            stored_parent_session_id,
        )

    async def test_stored_headless_role_is_reported_without_a_parent(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A stored ``headless`` role with no parent is reported as headless, not as a legacy sub-agent."""
        session_id: str = str(uuid4())
        await session_history_store.ensure_session(
            session_id=session_id,
            workdir=tmp_path,
            model_name="model-x",
            session_role="headless",
        )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summaries: list[LocalSessionSummaryDAO] = await finder.list_sessions()

        assert [(summary.session_role, summary.parent_session_id) for summary in summaries] == [
            ("headless", None)
        ]

    async def test_stored_non_canonical_parent_is_reported_as_no_parent(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A stored slug parent is never shown as a parent; the stored role is still reported."""
        session_id: str = str(uuid4())
        await session_history_store.ensure_session(
            session_id=session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=NON_CANONICAL_SESSION_ID,
            session_role="sub_agent",
        )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summaries: list[LocalSessionSummaryDAO] = await finder.list_sessions()

        assert [(summary.session_role, summary.parent_session_id) for summary in summaries] == [
            ("sub_agent", None)
        ]


class TestHelperSummaryCarriesLineage:
    """The helper's answer carries the lineage fields under their contract names."""

    async def test_find_live_session_reports_the_stored_lineage(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A live sub-agent found by id carries its stored parent and role."""
        parent_session_id: str = str(uuid4())
        child_session_id: str = str(uuid4())
        await session_history_store.ensure_session(
            session_id=child_session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=parent_session_id,
            session_role="sub_agent",
        )
        await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=child_session_id)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summary: LocalSessionSummaryDAO | None = await finder.find_live_session(session_id=child_session_id)

        assert summary is not None
        assert (summary.session_role, summary.parent_session_id) == ("sub_agent", parent_session_id)

    async def test_helper_json_carries_parent_session_id_and_session_role(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """The JSON the helper sends has ``parent_session_id`` and ``session_role``, and a primary has no parent."""
        parent_session_id: str = str(uuid4())
        child_session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=parent_session_id, workdir=tmp_path
        )
        await session_history_store.ensure_session(
            session_id=child_session_id,
            workdir=tmp_path,
            model_name="model-x",
            parent_session_id=parent_session_id,
            session_role="sub_agent",
        )
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        payloads: dict[str, dict] = {
            summary.session_id: summary.model_dump(mode="json") for summary in await finder.list_sessions()
        }

        assert payloads[child_session_id]["parent_session_id"] == parent_session_id
        assert payloads[child_session_id]["session_role"] == "sub_agent"
        assert payloads[parent_session_id]["parent_session_id"] is None
        assert payloads[parent_session_id]["session_role"] == "primary"


class TestListingSurvivesDamagedLineageData:
    """Lineage is extra information: unreadable or unknown lineage data never removes a session from the list."""

    @pytest.mark.skipif(
        os.geteuid() == 0, reason="root reads a chmod 000 directory, so it cannot be made unreadable"
    )
    @pytest.mark.ci_excluded(reason="needs a host CI does not have")
    async def test_unreadable_children_directory_does_not_fail_the_listing(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """An orchestrator whose ``children/`` directory cannot be read is skipped; every session is still listed."""
        orchestrator_session_id: str = str(uuid4())
        child_session_id: str = str(uuid4())
        await register_session_metadata(
            history_store=session_history_store, session_id=orchestrator_session_id, workdir=tmp_path
        )
        write_legacy_session_json(
            history_store=session_history_store, session_id=child_session_id, workdir=tmp_path
        )
        make_children_directory(
            history_store=session_history_store,
            parent_session_id=orchestrator_session_id,
            child_session_id=child_session_id,
        )
        children_dir: Path = session_history_store.root / orchestrator_session_id / "children"
        children_dir.chmod(0o000)
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        try:
            summaries: dict[str, LocalSessionSummaryDAO] = {
                summary.session_id: summary for summary in await finder.list_sessions()
            }
        finally:
            children_dir.chmod(0o700)

        assert set(summaries) == {orchestrator_session_id, child_session_id}
        assert (summaries[child_session_id].session_role, summaries[child_session_id].parent_session_id) == (
            "primary",
            None,
        )

    async def test_session_with_an_unknown_stored_role_is_listed_as_a_primary_root(
        self,
        session_history_store: FilesystemSessionHistoryStore,
        lease_store: SessionOwnershipLeaseStore,
        channel_gateway: ChannelGateway,
        tmp_path: Path,
    ) -> None:
        """A role this build does not know (a newer build wrote it) is read as absent, not as a broken session."""
        session_id: str = str(uuid4())
        write_legacy_session_json(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
        metadata_path: Path = session_history_store.root / session_id / "session.json"
        payload: dict = json.loads(metadata_path.read_text(encoding="utf-8"))
        payload["session_role"] = "role-from-a-newer-build"
        payload["parent_session_id"] = 42
        metadata_path.write_text(json.dumps(payload), encoding="utf-8")
        finder: LiveSessionFinder = build_finder(
            history_store=session_history_store, lease_store=lease_store, gateway=channel_gateway
        )

        summaries: list[LocalSessionSummaryDAO] = await finder.list_sessions()

        assert [
            (summary.session_id, summary.session_role, summary.parent_session_id) for summary in summaries
        ] == [(session_id, "primary", None)]


class TestSummaryRefusesNonCanonicalParent:
    """The DTO itself guarantees what the Electron contract validates strictly."""

    def test_summary_cannot_be_built_with_a_non_canonical_parent(self, tmp_path: Path) -> None:
        """A parent that is not a canonical UUID is refused when the summary is constructed."""
        session_id: str = str(uuid4())

        with pytest.raises(ValidationError):
            LocalSessionSummaryDAO(
                session_id=session_id,
                label="Session",
                short_id=session_id[:8],
                project_path=str(tmp_path),
                project_name=tmp_path.name,
                updated_at=datetime.now(timezone.utc),
                availability="stopped",
                activity="unknown",
                parent_session_id=NON_CANONICAL_SESSION_ID.upper(),
            )
