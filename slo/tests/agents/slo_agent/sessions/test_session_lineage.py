"""Decision rules of ``SessionLineageDAO`` (113.a.2.12 §3): who launched a session and which session it belongs to.

Pure decisions, no I/O. The writer side resolves what a ``slo run`` stores at creation; the reader side
resolves what a persisted session shows, including the legacy ``children/`` derivation for sessions written
before this change.
"""

from __future__ import annotations

import logging
from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO
from src.agents.slo_agent.sessions.lineage import SessionLineageDAO

INVALID_PARENT_LOG_MESSAGE: str = "session_parent_invalid"
NON_CANONICAL_SESSION_ID: str = "orch-named-session"


def _invalid_parent_warnings(*, caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the warnings that report a dropped parent session id."""
    return [record for record in caplog.records if record.getMessage() == INVALID_PARENT_LOG_MESSAGE]


class TestLineageForHeadlessRun:
    """What a ``slo run`` stores when its session is created."""

    def test_notify_session_makes_the_run_a_headless_child_of_that_session(self) -> None:
        """``--notify-session`` with a canonical UUID stores ``headless`` and that parent."""
        notify_session_id: str = str(uuid4())

        lineage: SessionLineageDAO = SessionLineageDAO.for_headless_run(
            notify_session_id=notify_session_id,
            pool_parent_session_id=None,
        )

        assert lineage == SessionLineageDAO(session_role="headless", parent_session_id=notify_session_id)

    def test_run_without_notify_session_is_a_headless_root(self) -> None:
        """A plain ``slo run`` stores ``headless`` with no parent."""
        lineage: SessionLineageDAO = SessionLineageDAO.for_headless_run(
            notify_session_id=None,
            pool_parent_session_id=None,
        )

        assert lineage == SessionLineageDAO(session_role="headless", parent_session_id=None)

    def test_non_canonical_notify_session_is_dropped_and_logged_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A slug parent is not stored; the run stays headless and the drop is logged exactly once."""
        caplog.set_level(logging.WARNING)

        lineage: SessionLineageDAO = SessionLineageDAO.for_headless_run(
            notify_session_id=NON_CANONICAL_SESSION_ID,
            pool_parent_session_id=None,
        )

        assert lineage == SessionLineageDAO(session_role="headless", parent_session_id=None)
        assert len(_invalid_parent_warnings(caplog=caplog)) == 1

    def test_pool_parent_makes_the_run_a_sub_agent_of_the_orchestrator(self) -> None:
        """A pool child stores ``sub_agent`` and the orchestrator's session id."""
        orchestrator_session_id: str = str(uuid4())

        lineage: SessionLineageDAO = SessionLineageDAO.for_headless_run(
            notify_session_id=None,
            pool_parent_session_id=orchestrator_session_id,
        )

        assert lineage == SessionLineageDAO(
            session_role="sub_agent", parent_session_id=orchestrator_session_id
        )

    def test_pool_parent_wins_over_a_notify_session(self) -> None:
        """A run started by the pool is a sub-agent even when a notify session is also present."""
        orchestrator_session_id: str = str(uuid4())

        lineage: SessionLineageDAO = SessionLineageDAO.for_headless_run(
            notify_session_id=str(uuid4()),
            pool_parent_session_id=orchestrator_session_id,
        )

        assert lineage == SessionLineageDAO(
            session_role="sub_agent", parent_session_id=orchestrator_session_id
        )

    def test_non_canonical_pool_parent_keeps_sub_agent_role_without_parent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A pool child whose orchestrator id is a slug stays a sub-agent with no parent, logged once."""
        caplog.set_level(logging.WARNING)

        lineage: SessionLineageDAO = SessionLineageDAO.for_headless_run(
            notify_session_id=None,
            pool_parent_session_id=NON_CANONICAL_SESSION_ID,
        )

        assert lineage == SessionLineageDAO(session_role="sub_agent", parent_session_id=None)
        assert len(_invalid_parent_warnings(caplog=caplog)) == 1


class TestLineageFromStoredFields:
    """What a persisted session shows, given its stored fields and the legacy ``children/`` index."""

    def test_stored_lineage_is_read_as_written(self, tmp_path: Path) -> None:
        """Stored fields are the answer when they are present and valid."""
        parent_session_id: str = str(uuid4())
        metadata = SessionHistoryMetadataDAO(
            session_id=str(uuid4()),
            workdir=tmp_path,
            parent_session_id=parent_session_id,
            session_role="sub_agent",
        )

        lineage: SessionLineageDAO = SessionLineageDAO.from_stored(
            metadata=metadata,
            legacy_parent_session_id=None,
        )

        assert lineage == SessionLineageDAO(session_role="sub_agent", parent_session_id=parent_session_id)

    def test_stored_parent_wins_over_a_different_legacy_children_directory(self, tmp_path: Path) -> None:
        """A stored parent is not replaced by the orchestrator whose ``children/`` directory also names the session."""
        stored_parent_session_id: str = str(uuid4())
        metadata = SessionHistoryMetadataDAO(
            session_id=str(uuid4()),
            workdir=tmp_path,
            parent_session_id=stored_parent_session_id,
            session_role="sub_agent",
        )

        lineage: SessionLineageDAO = SessionLineageDAO.from_stored(
            metadata=metadata,
            legacy_parent_session_id=str(uuid4()),
        )

        assert lineage == SessionLineageDAO(
            session_role="sub_agent", parent_session_id=stored_parent_session_id
        )

    def test_session_without_stored_parent_found_in_children_directory_is_sub_agent_of_that_parent(
        self, tmp_path: Path
    ) -> None:
        """A pre-113.a.2.12 pool child is nested under the orchestrator that owns its ``children/`` directory."""
        orchestrator_session_id: str = str(uuid4())
        metadata = SessionHistoryMetadataDAO(session_id=str(uuid4()), workdir=tmp_path)

        lineage: SessionLineageDAO = SessionLineageDAO.from_stored(
            metadata=metadata,
            legacy_parent_session_id=orchestrator_session_id,
        )

        assert lineage == SessionLineageDAO(
            session_role="sub_agent", parent_session_id=orchestrator_session_id
        )

    def test_legacy_child_of_non_canonical_orchestrator_is_sub_agent_without_parent(
        self, tmp_path: Path
    ) -> None:
        """A child under a slug-named orchestrator directory keeps the sub-agent role but shows no parent."""
        metadata = SessionHistoryMetadataDAO(session_id=str(uuid4()), workdir=tmp_path)

        lineage: SessionLineageDAO = SessionLineageDAO.from_stored(
            metadata=metadata,
            legacy_parent_session_id=NON_CANONICAL_SESSION_ID,
        )

        assert lineage == SessionLineageDAO(session_role="sub_agent", parent_session_id=None)

    def test_session_with_no_lineage_and_no_children_directory_is_a_primary_root(
        self, tmp_path: Path
    ) -> None:
        """A pre-113.a.2.12 session that no orchestrator owns is a primary root."""
        metadata = SessionHistoryMetadataDAO(session_id=str(uuid4()), workdir=tmp_path)

        lineage: SessionLineageDAO = SessionLineageDAO.from_stored(
            metadata=metadata,
            legacy_parent_session_id=None,
        )

        assert lineage == SessionLineageDAO(session_role="primary", parent_session_id=None)

    def test_non_canonical_stored_parent_is_treated_as_absent(self, tmp_path: Path) -> None:
        """A stored slug parent is not shown; with no children directory the session is a primary root."""
        metadata = SessionHistoryMetadataDAO(
            session_id=str(uuid4()),
            workdir=tmp_path,
            parent_session_id=NON_CANONICAL_SESSION_ID,
            session_role="headless",
        )

        lineage: SessionLineageDAO = SessionLineageDAO.from_stored(
            metadata=metadata,
            legacy_parent_session_id=None,
        )

        assert lineage == SessionLineageDAO(session_role="headless", parent_session_id=None)
