"""Tests for visualizer fleet overlays, orchestrator node, bounded observation and progress (94 a.3)."""

from __future__ import annotations

import hashlib
import json
import asyncio
import os
import threading
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.agents.slo_agent.history.dao import (
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
    SessionHistoryMetadataDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.orchestrator.dao import (
    ChildExecutionEvidenceDAO,
    ExecutionIndexDAO,
    FleetSnapshotDAO,
    OrchestratorRunState,
    StdoutCaptureIdentityDAO,
    SubAgentResultDAO,
    SubAgentStatusDAO,
)
from src.agents.slo_agent.orchestrator.fleet_store import FleetStore
from src.agents.slo_agent.orchestrator.task_preview import TaskPreview
from src.tui.jsonl_tail import JsonlTail
from src.tui.workflows.dao import SessionProgressSnapshotDAO, WorkflowSessionKeyDAO, WorkflowSessionRowDAO
from src.tui.workflow_visualizer_loader import (
    ChildSessionSummaryDAO,
    WorkflowVisualizerConfigDAO,
    OrchestratorNodeDAO,
    WorkflowDataDAO,
    WorkflowSessionNotFoundError,
    WorkflowVisualizerLoader,
    _CaptureView,
    _ObservationLimitError,
    _ObservationReader,
)
from tests.tui.workflow_history_files import (
    DISPATCH_ID as _DISPATCH,
    PARENT_SESSION_ID as _PARENT,
    RUN_ID as _RUN,
    WorkflowHistoryFiles,
    build_fleet_entry,
    build_history_event,
)


def _loader(*, root: Path) -> WorkflowVisualizerLoader:
    """Build a loader backed by a capture root for filesystem tests."""
    store: MagicMock = MagicMock()
    store.root = root
    return WorkflowVisualizerLoader(
        config=WorkflowVisualizerConfigDAO(session_reference="parent", follow=False),
        store=store,
    )


def test_context_delegates_to_shared_reader(tmp_path: Path) -> None:
    """Preserve the loader API while using only the lower-layer parser."""
    from src.agents.slo_agent.orchestrator.context_reader import OrchestratorContextReader
    from src.agents.slo_agent.orchestrator.context_dao import OrchestratorContextDAO

    context = OrchestratorContextDAO.build(system_prompt="private", user_prompt="private", model=None)
    with patch.object(OrchestratorContextReader, "load", return_value=context) as load:
        assert _loader(root=tmp_path).load_orchestrator_context(parent_session_id="parent") is context
    load.assert_called_once_with(history_root=tmp_path, parent_session_id="parent")


def test_overlay_populates_fleet_fields(tmp_path: Path) -> None:
    """Merges matching durable fleet fields into the discovered child."""
    child = ChildSessionSummaryDAO(session_id="child")
    fleet = FleetSnapshotDAO(
        orchestrator_session_id="parent",
        updated_at="2026-01-01T00:00:00+00:00",
        entries=[
            SubAgentStatusDAO(
                task_id="task",
                session_id="child",
                status="running",
                pid=42,
                heartbeat_phase="streaming",
                last_stdout_at=10.0,
            )
        ],
    )

    result = _loader(root=tmp_path)._overlay_fleet(
        child=child, entry=fleet.entries[0], parent_session_id="parent"
    )

    assert result.pid == 42
    assert result.heartbeat_phase == "streaming"
    assert result.last_stdout_at == 10.0
    assert result.liveness_state in {"healthy", "degraded", "silent"}


def test_overlay_noops_without_fleet(tmp_path: Path) -> None:
    """Leaves pre-fleet capture summaries unchanged."""
    child = ChildSessionSummaryDAO(session_id="child", status="completed")

    result = _loader(root=tmp_path)._overlay_fleet(child=child, entry=None, parent_session_id="parent")

    assert result == child


def test_overlay_reads_terminal_exit_code(tmp_path: Path) -> None:
    """Uses terminal status.json exit code for a fleet-overlaid child."""
    child_dir: Path = tmp_path / "parent" / "children" / "child"
    child_dir.mkdir(parents=True)
    (child_dir / "status.json").write_text(
        '{"task_id":"task","session_id":"child","status":"failed","exit_code":7}',
        encoding="utf-8",
    )
    fleet = FleetSnapshotDAO(
        orchestrator_session_id="parent",
        updated_at="2026-01-01T00:00:00+00:00",
        entries=[SubAgentStatusDAO(task_id="task", session_id="child", status="failed")],
    )

    result = _loader(root=tmp_path)._overlay_fleet(
        child=ChildSessionSummaryDAO(session_id="child"), entry=fleet.entries[0], parent_session_id="parent"
    )

    assert result.exit_code == 7


def test_overlay_fleet_when_status_file_exists_uses_terminal_status(tmp_path: Path) -> None:
    """Terminal status.json overrides a stale discovery status."""
    child_dir: Path = tmp_path / "parent" / "children" / "child"
    child_dir.mkdir(parents=True)
    (child_dir / "status.json").write_text(
        '{"task_id":"task","session_id":"child","status":"failed","exit_code":7}',
        encoding="utf-8",
    )
    fleet = FleetSnapshotDAO(
        orchestrator_session_id="parent",
        updated_at="2026-01-01T00:00:00+00:00",
        entries=[SubAgentStatusDAO(task_id="task", session_id="child", status="running")],
    )

    result = _loader(root=tmp_path)._overlay_fleet(
        child=ChildSessionSummaryDAO(session_id="child", status="running"),
        entry=fleet.entries[0],
        parent_session_id="parent",
    )

    assert result.status == "failed"
    assert result.exit_code == 7


def test_build_orchestrator_node_reads_status(tmp_path: Path) -> None:
    """Builds the orchestrator node from its self-reported durable status."""
    session_dir: Path = tmp_path / "parent"
    session_dir.mkdir()
    (session_dir / "orchestrator.json").write_text(
        '{"workflow_id":"wf","orchestrator_session_id":"parent","pid":11,'
        '"state":"running","phase":"streaming","updated_at":"2026-01-01T00:00:00+00:00"}',
        encoding="utf-8",
    )

    result = _loader(root=tmp_path)._build_orchestrator_node(parent_session_id="parent")

    assert result.state == "running"
    assert result.phase == "streaming"
    assert result.pid == 11


def test_build_orchestrator_node_defaults_unknown(tmp_path: Path) -> None:
    """Builds an unknown node when a pre-71 session has no status file."""
    result = _loader(root=tmp_path)._build_orchestrator_node(parent_session_id="parent")

    assert result.state == "unknown"
    assert result.phase == "awaiting_provider_stream"


# ---------------------------------------------------------------------------
# Feature 94 a.3: bounded observation group, incarnation identity, enrichment
# ---------------------------------------------------------------------------

_EXEC_A: str = "5e6f7a8b-9c0d-4e1f-a2b3-c4d5e6f7a8b9"
_EXEC_B: str = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_MIB: int = 1024 * 1024


def _observer(*, root: Path) -> WorkflowVisualizerLoader:
    """Build a loader over a real store with an exact parent id."""
    return WorkflowVisualizerLoader(
        config=WorkflowVisualizerConfigDAO(session_reference=_PARENT, follow=False),
        store=FilesystemSessionHistoryStore(root=root),
    )


@pytest.fixture
def layout(tmp_path: Path) -> WorkflowHistoryFiles:
    """Return a temp-owned history layout."""
    return WorkflowHistoryFiles(root=tmp_path / "history")


@pytest.fixture
def no_full_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if any observation path loads, recovers or resolves full history."""

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("full-history or recovery path used by observation")

    monkeypatch.setattr(FilesystemSessionHistoryStore, "load_events", _forbidden)
    monkeypatch.setattr(FilesystemSessionHistoryStore, "_load_events_sync", _forbidden)
    monkeypatch.setattr(FilesystemSessionHistoryStore, "resolve_session_reference", _forbidden)


class TestObservationGroup:
    """``load_observation_group`` bounds every read before decode."""

    async def test_list_poll_never_loads_full_parent_history(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Parent history above the byte budget is read only as a bounded suffix."""
        filler: list[SessionHistoryEventDAO] = [
            build_history_event(session_id=_PARENT, sequence=index, kind="user_message", content="f" * 2048)
            for index in range(1, 1_200)
        ]
        spawned = build_history_event(
            session_id=_PARENT, sequence=1_200, kind="sub_agent_spawned", metadata={"sub_agent_id": "child-a"}
        )
        events_path: Path = layout.history(session_id=_PARENT, events=[*filler, spawned])
        before: bytes = events_path.read_bytes()

        group = await _observer(root=layout.root).load_observation_group()

        assert events_path.stat().st_size > 2 * _MIB
        assert group.availability == "available"
        assert [child.session_id for child in group.children] == ["child-a"]
        assert 0 < len(group.parent_events) <= 2_000
        assert events_path.read_bytes() == before

    @pytest.mark.parametrize("name", ["fleet.json", "execution-index.v1.json"])
    async def test_observation_discovery_limits_before_decode(
        self, layout: WorkflowHistoryFiles, monkeypatch: pytest.MonkeyPatch, no_full_history: None, name: str
    ) -> None:
        """Oversized membership evidence makes the group unavailable without decoding it."""
        (layout.root / _PARENT / name).write_bytes(b"{" + b" " * (2 * _MIB) + b"}")

        def _no_decode(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("oversized evidence decoded")

        monkeypatch.setattr(FleetSnapshotDAO, "model_validate_json", _no_decode)
        monkeypatch.setattr(ExecutionIndexDAO, "model_validate_json", _no_decode)

        group = await _observer(root=layout.root).load_observation_group()

        assert group.availability == "unavailable"
        assert group.children == []
        assert group.notice == "Workflow group unavailable; retrying on the next refresh."

    async def test_child_directory_limit_is_unavailable_not_truncated(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """2,000 child directories are listed; 2,001 make the group unavailable."""
        for index in range(2_000):
            layout.child_dir(child=f"c{index:04d}")
        loader = _observer(root=layout.root)

        full = await loader.load_observation_group()
        layout.child_dir(child="c2000")
        over = await loader.load_observation_group()

        assert (full.availability, len(full.children)) == ("available", 2_000)
        assert (over.availability, over.children) == ("unavailable", [])
        assert over.notice == "Too many child sessions to observe."

    async def test_malformed_fleet_is_unavailable_not_empty(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """An unreadable membership authority never reads as an empty fleet."""
        (layout.root / _PARENT / "fleet.json").write_text("{not json", encoding="utf-8")

        group = await _observer(root=layout.root).load_observation_group()

        assert group.availability == "unavailable"

    async def test_symlinked_children_root_is_unavailable(
        self, layout: WorkflowHistoryFiles, tmp_path: Path, no_full_history: None
    ) -> None:
        """A children directory that escapes the root through a symlink is refused."""
        outside: Path = tmp_path / "outside"
        (outside / "planted").mkdir(parents=True)
        (layout.root / _PARENT / "children").symlink_to(outside, target_is_directory=True)

        group = await _observer(root=layout.root).load_observation_group()

        assert group.availability == "unavailable"
        assert group.children == []

    async def test_fleet_order_then_sorted_legacy_extras_and_run_id(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Fleet registration order leads; directory-only extras follow sorted; run_id from index."""
        layout.child_dir(child="z-extra")
        layout.child_dir(child="a-extra")
        layout.fleet(
            entries=[
                build_fleet_entry(child="second", preview="p2"),
                build_fleet_entry(child="first", preview="p1"),
            ]
        )

        group = await _observer(root=layout.root).load_observation_group()

        assert [child.session_id for child in group.children] == ["second", "first", "a-extra", "z-extra"]
        assert group.run_id == _RUN

    async def test_oversized_status_and_context_degrade_per_child(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Oversized orchestrator status or spawn context degrade that field, not the group."""
        (layout.root / _PARENT / "orchestrator.json").write_bytes(b" " * (2 * _MIB + 1))
        (layout.child_dir(child="legacy") / "spawn_context.json").write_bytes(b" " * (2 * _MIB + 1))

        group = await _observer(root=layout.root).load_observation_group()

        assert group.availability == "available"
        assert group.orchestrator is not None and group.orchestrator.state == "unknown"
        assert group.children[0].task_text == ""
        assert group.children[0].has_spawn_context is False

    async def test_verified_terminal_status_rewrite_is_not_trusted(
        self, layout: WorkflowHistoryFiles, monkeypatch: pytest.MonkeyPatch, no_full_history: None
    ) -> None:
        """status.json rewritten after verification shows the fleet exit code; matching bytes are kept."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        entry = build_fleet_entry(child="child-a", status="completed", execution_id=_EXEC_A).model_copy(
            update={"exit_code": 3}
        )
        layout.fleet(entries=[entry])
        _terminal(layout=layout, evidence=evidence)
        loader = _observer(root=layout.root)
        matching = (await loader.load_observation_group()).children[0]
        verify = FleetStore.verify_execution

        def _verify_then_rewrite(**kwargs: object) -> Optional[ChildExecutionEvidenceDAO]:
            verified = verify(**kwargs)  # type: ignore[arg-type]
            (layout.child_dir(child="child-a") / "status.json").write_bytes(
                SubAgentResultDAO(task_id="task", session_id="child-a", status="completed", exit_code=99)
                .model_dump_json()
                .encode()
            )
            return verified

        monkeypatch.setattr(FleetStore, "verify_execution", _verify_then_rewrite)

        rewritten = (await loader.load_observation_group()).children[0]

        assert (matching.status, matching.exit_code) == ("completed", 0)
        assert (rewritten.execution_verified, rewritten.status) == (True, "completed")
        assert rewritten.exit_code == 3


class TestChildIncarnation:
    """Modern children trust old-shaped files only through matching evidence."""

    async def test_verified_running_child_supplies_full_task_and_identity(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Matching sibling/index/digest give full task text and execution/dispatch identity."""
        prompt: str = "Implement " + "x" * 200
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt=prompt)
        layout.fleet(
            entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A, preview="registry preview")]
        )

        child = (await _observer(root=layout.root).load_observation_group()).children[0]

        assert (child.execution_id, child.dispatch_id) == (_EXEC_A, _DISPATCH)
        assert (child.task_text, child.task_text_complete) == (prompt, True)
        assert child.prompt_preview == TaskPreview.build(task_text=prompt)
        assert child.has_stdout_capture is True
        assert child.status == "running"

    async def test_reused_pending_child_never_uses_old_task_or_capture(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """An index naming a new incarnation over an old sibling yields only the registry preview."""
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="OLD TASK")
        layout.fleet(
            entries=[
                build_fleet_entry(
                    child="child-a", status="pending", execution_id=_EXEC_B, preview="new preview"
                )
            ]
        )

        child = (await _observer(root=layout.root).load_observation_group()).children[0]

        assert child.execution_id == _EXEC_B
        assert (child.task_text, child.task_text_complete) == ("new preview", False)
        assert child.has_stdout_capture is False
        assert child.has_spawn_context is False
        assert child.status == "pending"
        assert child.dispatch_id == ""

    async def test_context_rewritten_after_evidence_is_not_trusted(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A context whose bytes no longer match the sibling digest supplies no task text."""
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="REAL")
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A, preview="preview")])
        layout.context(child="child-a", prompt="FORGED", execution_id=_EXEC_A)

        child = (await _observer(root=layout.root).load_observation_group()).children[0]

        assert "FORGED" not in child.task_text
        assert child.task_text_complete is False

    async def test_status_file_is_trusted_only_for_verified_terminal_incarnation(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """An old incarnation's status.json never overrides a reused child's fleet status."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="OLD")
        _terminal(layout=layout, evidence=evidence, status="failed")
        loader = _observer(root=layout.root)
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="failed", execution_id=_EXEC_A)])
        verified = (await loader.load_observation_group()).children[0]
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="pending", execution_id=_EXEC_B)])

        reused = (await loader.load_observation_group()).children[0]

        assert (verified.status, verified.exit_code, verified.execution_verified) == ("failed", 0, True)
        assert (reused.status, reused.exit_code, reused.execution_verified) == ("pending", None, False)

    async def test_legacy_child_keeps_full_prompt_with_task_preview(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Without an execution index a legacy child keeps its full prompt and a 150-point preview."""
        prompt: str = "y" * 400
        layout.context(child="legacy", prompt=prompt)

        child = (await _observer(root=layout.root).load_observation_group()).children[0]

        assert (child.execution_id, child.task_text, child.task_text_complete) == ("", prompt, True)
        assert child.prompt_preview == "y" * 149 + "…"


def _row(
    *, child: str = "child-a", execution_id: str = _EXEC_A, status: str = "running"
) -> WorkflowSessionRowDAO:
    """Build an attached child row with a registry preview."""
    return WorkflowSessionRowDAO(
        key=WorkflowSessionKeyDAO(orchestrator_session_id=_PARENT, session_id=child),
        role="child",
        task_id="task",
        execution_id=execution_id,
        dispatch_id=_DISPATCH,
        status=status,
        task_text="registry preview",
        task_text_complete=False,
    )


class TestEnrichTaskRow:
    """``enrich_task_row`` reads only matching bounded spawn context."""

    async def test_matching_context_enriches_full_task(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A verified matching incarnation replaces the preview with the full task."""
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="FULL TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])

        row = await _observer(root=layout.root).enrich_task_row(row=_row())

        assert (row.task_text, row.task_text_complete) == ("FULL TASK", True)
        assert (row.key, row.status, row.execution_id) == (_row().key, "running", _EXEC_A)

    @pytest.mark.parametrize("case", ["mismatch", "missing", "pending", "parent", "legacy_row"])
    async def test_unverifiable_context_returns_original_row(
        self, layout: WorkflowHistoryFiles, no_full_history: None, case: str
    ) -> None:
        """Mismatched, missing or pending evidence, parent and legacy rows keep the original row."""
        if case != "missing":
            layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="OLD")
            layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        if case == "pending":
            layout.publish(
                evidence=ChildExecutionEvidenceDAO.pending(
                    session_id="child-a", execution_id=_EXEC_A, dispatch_id=_DISPATCH
                )
            )
        rows: dict[str, WorkflowSessionRowDAO] = {
            "mismatch": _row(execution_id=_EXEC_B),
            "missing": _row(),
            "pending": _row(),
            "parent": WorkflowSessionRowDAO(
                key=WorkflowSessionKeyDAO(orchestrator_session_id=_PARENT, session_id=_PARENT),
                role="orchestrator",
                status="running",
                task_text="Orchestrator",
                task_text_complete=True,
            ),
            "legacy_row": _row(execution_id=""),
        }

        result = await _observer(root=layout.root).enrich_task_row(row=rows[case])

        assert result == rows[case]

    async def test_row_from_another_parent_is_rejected(self, layout: WorkflowHistoryFiles) -> None:
        """A row naming a different orchestrator is not this loader's member."""
        foreign = WorkflowSessionRowDAO(
            key=WorkflowSessionKeyDAO(orchestrator_session_id="other", session_id="child-a"),
            role="child",
            status="running",
            task_text="t",
            task_text_complete=False,
        )

        with pytest.raises(ValueError):
            await _observer(root=layout.root).enrich_task_row(row=foreign)


# ---------------------------------------------------------------------------
# Feature 94 a.3: load_session_progress
# ---------------------------------------------------------------------------

_SENTINEL: str = "PRIVATE-SENTINEL-94"


def _parent_row(*, status: str = "running") -> WorkflowSessionRowDAO:
    """Build the parent orchestrator row with a run identity."""
    return WorkflowSessionRowDAO(
        key=WorkflowSessionKeyDAO(orchestrator_session_id=_PARENT, session_id=_PARENT),
        role="orchestrator",
        status=status,
        dispatch_id=_RUN,
        task_text="Orchestrator",
        task_text_complete=True,
    )


def _terminal(
    *, layout: WorkflowHistoryFiles, evidence: ChildExecutionEvidenceDAO, status: str = "completed"
) -> None:
    """Write status.json for ``evidence`` and publish its terminal phase."""
    data: bytes = (
        SubAgentResultDAO(task_id="task", session_id=evidence.session_id, status=status, exit_code=0)  # type: ignore[arg-type]
        .model_dump_json()
        .encode()
    )
    (layout.child_dir(child=evidence.session_id) / "status.json").write_bytes(data)
    layout.publish(evidence=evidence.terminal(status=status, status_sha256=hashlib.sha256(data).hexdigest()))  # type: ignore[arg-type]


def _canonical(*, layout: WorkflowHistoryFiles, session_id: str, answer: str, terminal: bool) -> Path:
    """Write canonical history with one user turn carrying a private sentinel."""
    events: list[SessionHistoryEventDAO] = [
        build_history_event(
            session_id=session_id, sequence=1, kind="user_message", content=answer, metadata={"x": _SENTINEL}
        ),
    ]
    if terminal:
        events.append(build_history_event(session_id=session_id, sequence=2, kind="run_completed"))
    return layout.history(session_id=session_id, events=events)


def _text(*, snapshot: SessionProgressSnapshotDAO) -> str:
    """Return every public entry serialized, for content and privacy assertions."""
    return "".join(entry.model_dump_json() for entry in snapshot.entries)


class TestThinkingChunkSpacing:
    """Provider fragments survive the real capture observation boundary."""

    @pytest.mark.parametrize("shape", ["summary_list", "summary", "thinking", "text", "content"])
    async def test_stream_fragments_keep_exact_whitespace(
        self, layout: WorkflowHistoryFiles, shape: str
    ) -> None:
        """No chunk trimming, space inference, or capture reread duplication is permitted."""
        from langchain_core.messages import AIMessageChunk
        from src.agents.slo_agent.assistant_chunk_normalizer import AssistantChunkNormalizer

        fragments = [
            "I",
            " ",
            "need",
            " to",
            " sort",
            " out",
            " re",
            "main",
            "ing",
            "\n\n",
            "**Next**",
            "  \n",
            "    literal  code\n",
        ]
        normalizer = AssistantChunkNormalizer(iteration=1)
        events: list[dict[str, object]] = []
        for fragment in fragments:
            block: dict[str, object] = {"type": "reasoning"}
            if shape == "summary_list":
                block["summary"] = [{"type": "summary_text", "text": fragment}]
            else:
                block[shape] = fragment
            events.extend(
                event.model_dump(mode="json")
                for event in normalizer.absorb_chunk(chunk=AIMessageChunk(content=[block]))
            )
        events.extend(
            event.model_dump(mode="json")
            for event in normalizer.absorb_chunk(chunk=AIMessageChunk(content="Assistant keeps spaces."))
        )
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.capture(child="child-a", events=events)
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        loader = _observer(root=layout.root)
        first = await loader.load_session_progress(row=_row())
        again = await loader.load_session_progress(row=_row())
        reopened = await _observer(root=layout.root).load_session_progress(row=_row())

        assert first.entries[0].content == "".join(fragments)
        assert first.entries[1].answer == "Assistant keeps spaces."
        assert again.entries == reopened.entries == first.entries
        # Completed history carries the normalizer's authoritative thinking_end content.
        history = [
            build_history_event(
                session_id="child-a",
                sequence=index + 1,
                kind="assistant_delta",
                delta_kind=event["kind"],
                delta=event.get("delta"),
                block_id=event.get("block_id"),
            )
            for index, event in enumerate(events)
        ]
        history.extend(
            [
                build_history_event(
                    session_id="child-a",
                    sequence=len(history) + 1,
                    kind="assistant_delta",
                    delta_kind="thinking_end",
                    block_id="thinking:1:0",
                    content="".join(fragments),
                ),
                build_history_event(session_id="child-a", sequence=len(history) + 2, kind="run_completed"),
            ]
        )
        layout.history(session_id="child-a", events=history)
        _terminal(layout=layout, evidence=evidence)
        replay = await loader.load_session_progress(row=_row(status="completed"))
        assert len(replay.entries) == 1
        assert replay.entries[0].reasoning == "".join(fragments)
        assert replay.entries[0].answer == "Assistant keeps spaces."


class TestLoadSessionProgress:
    """``load_session_progress`` picks one safe source and never concatenates."""

    @pytest.mark.parametrize("sibling", ["old_running", "new_pending"])
    async def test_pending_reused_session_does_not_show_old_capture(
        self, layout: WorkflowHistoryFiles, no_full_history: None, sibling: str
    ) -> None:
        """A reused session path waiting for its new incarnation shows no old task or capture."""
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="OLD TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="pending", execution_id=_EXEC_B)])
        if sibling == "new_pending":
            layout.publish(
                evidence=ChildExecutionEvidenceDAO.pending(
                    session_id="child-a", execution_id=_EXEC_B, dispatch_id=_DISPATCH
                )
            )

        snapshot = await _observer(root=layout.root).load_session_progress(
            row=_row(execution_id=_EXEC_B, status="pending")
        )

        assert (snapshot.availability, snapshot.entries) == ("empty", ())
        assert "OLD" not in _text(snapshot=snapshot) + snapshot.task_text
        assert "live-child-a" not in _text(snapshot=snapshot)
        assert (snapshot.task_text, snapshot.task_text_complete) == ("registry preview", False)
        assert snapshot.final_read_complete is False
        assert snapshot.abort_target is None
        assert snapshot.notice == "Waiting for this session's progress."

    async def test_live_child_uses_capture_not_canonical(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A running child shows its incomplete live capture, never canonical duplicates."""
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        _canonical(layout=layout, session_id="child-a", answer="CANONICAL", terminal=False)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row())

        assert [entry.answer for entry in snapshot.entries] == ["live-child-a"]
        assert "CANONICAL" not in _text(snapshot=snapshot)
        assert snapshot.availability == "available"
        assert snapshot.source_generation.startswith(f"capture:{_EXEC_A}:")
        assert (snapshot.task_text, snapshot.task_text_complete) == ("TASK", True)
        assert (snapshot.execution_id, snapshot.dispatch_id) == (_EXEC_A, _DISPATCH)
        assert snapshot.final_read_complete is False

    async def test_live_and_terminal_progress_sources(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Live capture while running; canonical replay after terminal; final only with terminal record."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        loader = _observer(root=layout.root)
        live = await loader.load_session_progress(row=_row())
        _terminal(layout=layout, evidence=evidence)
        _canonical(layout=layout, session_id="child-a", answer="FINAL ANSWER", terminal=True)

        terminal = await loader.load_session_progress(row=_row(status="completed"))

        assert [entry.answer for entry in live.entries] == ["live-child-a"]
        assert [entry.content for entry in terminal.entries] == ["FINAL ANSWER"]
        assert "live-child-a" not in _text(snapshot=terminal)
        assert _SENTINEL not in _text(snapshot=terminal) and "SYSTEM-PRIVATE" not in _text(snapshot=terminal)
        assert terminal.source_generation.startswith(f"canonical:{_EXEC_A}:")
        assert terminal.source_generation != live.source_generation
        assert (terminal.status, terminal.final_read_complete) == ("completed", True)
        assert terminal.notice == "Showing session history; it may include earlier runs."

    async def test_terminal_without_terminal_record_is_not_final(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Canonical history that has not flushed its terminal record keeps polling."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="completed", execution_id=_EXEC_A)])
        _terminal(layout=layout, evidence=evidence)
        _canonical(layout=layout, session_id="child-a", answer="PARTIAL", terminal=False)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(status="completed"))

        assert [entry.content for entry in snapshot.entries] == ["PARTIAL"]
        assert snapshot.final_read_complete is False

    async def test_terminal_without_history_uses_complete_capture(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """No canonical history: a matching capture with a run terminal event is a final read."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="completed", execution_id=_EXEC_A)])
        identity = layout.capture(
            child="child-a", events=[{"kind": "text_delta", "delta": "done"}, {"kind": "run_completed"}]
        )
        evidence = evidence.model_copy(update={"stdout_identity": identity})
        _terminal(layout=layout, evidence=evidence)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(status="completed"))

        assert [entry.answer for entry in snapshot.entries] == ["done"]
        assert snapshot.final_read_complete is True

    async def test_terminal_without_history_or_complete_capture_keeps_polling(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """An incomplete terminal capture is shown but not final."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="completed", execution_id=_EXEC_A)])
        _terminal(layout=layout, evidence=evidence)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(status="completed"))

        assert [entry.answer for entry in snapshot.entries] == ["live-child-a"]
        assert snapshot.final_read_complete is False

    async def test_confirmed_pending_abort_is_an_empty_final_read(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A child aborted before spawn has no capture or history; its empty result is final."""
        pending = ChildExecutionEvidenceDAO.pending(
            session_id="child-a", execution_id=_EXEC_A, dispatch_id=_DISPATCH
        )
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="aborted", execution_id=_EXEC_A)])
        _terminal(layout=layout, evidence=pending, status="aborted")

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(status="aborted"))

        assert (snapshot.availability, snapshot.entries, snapshot.final_read_complete) == ("empty", (), True)

    async def test_live_without_capture_falls_back_with_notice(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Running without a trusted capture shows canonical history labelled live-capture-unavailable."""
        digest = layout.context(child="child-a", prompt="TASK", execution_id=_EXEC_A)
        layout.publish(
            evidence=ChildExecutionEvidenceDAO.pending(
                session_id="child-a", execution_id=_EXEC_A, dispatch_id=_DISPATCH
            ).running(stdout_identity=None, spawn_context_sha256=digest)
        )
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        _canonical(layout=layout, session_id="child-a", answer="HISTORY", terminal=False)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row())

        assert [entry.content for entry in snapshot.entries] == ["HISTORY"]
        assert snapshot.notice == "Live capture unavailable; showing session history."
        assert snapshot.final_read_complete is False

    async def test_no_capture_and_no_history_is_unavailable(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A legacy running child with no capture and no history is unavailable, not empty."""
        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(execution_id=""))

        assert (snapshot.availability, snapshot.entries) == ("unavailable", ())
        assert snapshot.notice == "Progress unavailable; retrying."

    async def test_parent_live_capture_then_terminal_history(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """The parent reads its stdout capture while running and its canonical events when terminal."""
        capture: Path = layout.root / _PARENT / "stdout.jsonl"
        capture.write_text(
            json.dumps({"kind": "text_delta", "delta": "parent-live"}) + "\n", encoding="utf-8"
        )
        _canonical(layout=layout, session_id=_PARENT, answer="PARENT-HISTORY", terminal=True)
        loader = _observer(root=layout.root)

        live = await loader.load_session_progress(row=_parent_row())
        terminal = await loader.load_session_progress(row=_parent_row(status="completed"))

        assert [entry.answer for entry in live.entries] == ["parent-live"]
        assert live.source_generation.startswith(f"capture:{_RUN}:")
        assert [entry.content for entry in terminal.entries] == ["PARENT-HISTORY"]
        assert (terminal.dispatch_id, terminal.final_read_complete) == (_RUN, True)

    async def test_incarnation_change_during_read_returns_stale(
        self, layout: WorkflowHistoryFiles, monkeypatch: pytest.MonkeyPatch, no_full_history: None
    ) -> None:
        """Evidence replaced while the capture is read discards the late content."""
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        real_observe = _CaptureView.observe

        def _observe_then_reuse(view: _CaptureView) -> object:
            observation = real_observe(view)
            layout.fleet(entries=[build_fleet_entry(child="child-a", status="pending", execution_id=_EXEC_B)])
            return observation

        monkeypatch.setattr(_CaptureView, "observe", _observe_then_reuse)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row())

        assert (snapshot.availability, snapshot.entries) == ("stale", ())
        assert snapshot.final_read_complete is False

    async def test_history_read_failure_is_unavailable_not_raised(
        self, layout: WorkflowHistoryFiles, monkeypatch: pytest.MonkeyPatch, no_full_history: None
    ) -> None:
        """A failing bounded history read becomes a safe unavailable snapshot without error text."""

        async def _fail(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk exploded: secret path")

        monkeypatch.setattr(FilesystemSessionHistoryStore, "load_observation_window", _fail)

        snapshot = await _observer(root=layout.root).load_session_progress(
            row=_parent_row(status="completed")
        )

        assert snapshot.availability == "unavailable"
        assert "secret" not in (snapshot.notice or "")

    async def test_row_from_another_parent_is_rejected(self, layout: WorkflowHistoryFiles) -> None:
        """Progress is refused for rows outside this loader's parent."""
        foreign = WorkflowSessionRowDAO(
            key=WorkflowSessionKeyDAO(orchestrator_session_id="other", session_id="other"),
            role="orchestrator",
            status="running",
            task_text="t",
            task_text_complete=True,
        )

        with pytest.raises(ValueError):
            await _observer(root=layout.root).load_session_progress(row=foreign)

    async def test_progress_tail_rotation_and_limits(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Split, corrupt and oversized lines stay bounded; replacement resets with a notice."""
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        loader = _observer(root=layout.root)
        capture: Path = layout.child_dir(child="child-a") / "stdout.jsonl"
        first = await loader.load_session_progress(row=_row())
        with capture.open("ab") as handle:
            handle.write(b"not-json\n")
            handle.write(json.dumps({"kind": "text_delta", "delta": "z" * (2 * _MIB + 10)}).encode() + b"\n")
            handle.write(b'{"kind": "text_delta", "delta": " more"')
        split = await loader.load_session_progress(row=_row())
        with capture.open("ab") as handle:
            handle.write(b"}\n")
        joined = await loader.load_session_progress(row=_row())
        unchanged = await loader.load_session_progress(row=_row())

        assert [entry.answer for entry in split.entries] == ["live-child-a"]
        assert split.notice == "Earlier output omitted from this view."
        assert [entry.answer for entry in joined.entries] == ["live-child-a more"]
        assert joined.source_generation == first.source_generation
        assert joined.revision != first.revision
        assert unchanged.revision == joined.revision
        assert sum(len(entry.model_dump_json()) for entry in joined.entries) <= 2 * _MIB

    async def test_capture_replacement_resets_view(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A replaced capture of the same incarnation is a new source generation with a reset notice."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        loader = _observer(root=layout.root)
        before = await loader.load_session_progress(row=_row())
        capture: Path = layout.child_dir(child="child-a") / "stdout.jsonl"
        replacement: Path = capture.with_name("replacement.jsonl")
        replacement.write_text(json.dumps({"kind": "text_delta", "delta": "fresh"}) + "\n", encoding="utf-8")
        os.replace(replacement, capture)
        status = os.stat(capture)
        layout.publish(
            evidence=evidence.model_copy(
                update={
                    "stdout_identity": StdoutCaptureIdentityDAO(device=status.st_dev, inode=status.st_ino)
                }
            )
        )

        after = await loader.load_session_progress(row=_row())

        assert [entry.answer for entry in after.entries] == ["fresh"]
        assert after.source_generation != before.source_generation
        assert after.notice == "Progress source restarted; showing new output."

    async def test_partial_canonical_window_never_falls_back_to_full_history(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Canonical history above the budget shows only the bounded suffix with the omission notice."""
        events: list[SessionHistoryEventDAO] = [
            build_history_event(
                session_id=_PARENT, sequence=index, kind="user_message", content=f"{index}:" + "h" * 4096
            )
            for index in range(1, 700)
        ]
        events.append(build_history_event(session_id=_PARENT, sequence=700, kind="run_completed"))
        layout.history(session_id=_PARENT, events=events)

        snapshot = await _observer(root=layout.root).load_session_progress(
            row=_parent_row(status="completed")
        )

        assert 0 < len(snapshot.entries) < 699
        assert snapshot.entries[-1].content is not None and snapshot.entries[-1].content.startswith("699:")
        assert "Earlier output omitted from this view." in (snapshot.notice or "")
        assert snapshot.final_read_complete is True


async def test_concurrent_progress_reads_never_duplicate_capture_text(
    layout: WorkflowHistoryFiles, monkeypatch: pytest.MonkeyPatch, no_full_history: None
) -> None:
    """Two overlapping reads of one row's capture absorb each new delta exactly once."""
    capture: Path = layout.child_dir(child="child-a") / "stdout.jsonl"
    capture.write_text(json.dumps({"kind": "text_delta", "delta": "hello "}) + "\n", encoding="utf-8")
    loader = _observer(root=layout.root)
    row = _row(execution_id="")
    await loader.load_session_progress(row=row)
    with capture.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"kind": "text_delta", "delta": "world"}) + "\n")
    barrier = threading.Barrier(2, timeout=1.0)
    real_read = JsonlTail._read_appended

    def _meet_then_read(tail: JsonlTail, **kwargs: object) -> object:
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return real_read(tail, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(JsonlTail, "_read_appended", _meet_then_read)
    first, second = await asyncio.gather(
        loader.load_session_progress(row=row), loader.load_session_progress(row=row)
    )
    monkeypatch.setattr(JsonlTail, "_read_appended", real_read)
    later = await loader.load_session_progress(row=row)

    assert [entry.answer for entry in first.entries] == ["hello world"]
    assert [entry.answer for entry in second.entries] == ["hello world"]
    assert [entry.answer for entry in later.entries] == ["hello world"]


async def test_capture_view_cache_is_bounded(layout: WorkflowHistoryFiles, no_full_history: None) -> None:
    """Observing more than 64 live captures retains only the 64 most recent views."""
    loader = _observer(root=layout.root)
    for index in range(65):
        child: str = f"c{index:02d}"
        layout.capture(child=child, events=[{"kind": "text_delta", "delta": child}])
        snapshot = await loader.load_session_progress(row=_row(child=child, execution_id=""))
        assert [entry.answer for entry in snapshot.entries] == [child]

    assert len(loader._capture_views) == 64
    assert all(path.parent.name != "c00" for path, _ in loader._capture_views)


def _runs(*, session_id: str, boundaries: list[str]) -> list[SessionHistoryEventDAO]:
    """Build canonical events: each boundary kind preceded by one visible user turn."""
    events: list[SessionHistoryEventDAO] = []
    for index, kind in enumerate(boundaries):
        events.append(
            build_history_event(
                session_id=session_id, sequence=2 * index + 1, kind="user_message", content=f"turn-{index}"
            )
        )
        events.append(build_history_event(session_id=session_id, sequence=2 * index + 2, kind=kind))
    return events


class TestFinalReadMatchesCurrentExecution:
    """``final_read_complete`` needs the current run's terminal record or a confirmed pending abort."""

    async def test_reused_child_with_earlier_run_terminal_is_not_final(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """An earlier run's run_completed followed by a newer open run never completes the read."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_B, prompt="NEW TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="completed", execution_id=_EXEC_B)])
        _terminal(layout=layout, evidence=evidence)
        layout.history(
            session_id="child-a",
            events=_runs(session_id="child-a", boundaries=["run_started", "run_completed", "run_started"]),
        )

        snapshot = await _observer(root=layout.root).load_session_progress(
            row=_row(execution_id=_EXEC_B, status="completed")
        )

        assert snapshot.availability == "available"
        assert snapshot.final_read_complete is False

    async def test_resumed_parent_with_earlier_run_terminal_is_not_final(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A resumed parent whose window still holds the previous run's terminal keeps polling."""
        layout.history(
            session_id=_PARENT,
            events=_runs(session_id=_PARENT, boundaries=["run_started", "run_aborted", "run_started"]),
        )

        snapshot = await _observer(root=layout.root).load_session_progress(
            row=_parent_row(status="completed")
        )

        assert snapshot.availability == "available"
        assert snapshot.final_read_complete is False

    async def test_latest_run_terminal_after_latest_start_is_final(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """The newest run's terminal record after its run_started completes the read."""
        layout.history(
            session_id=_PARENT,
            events=_runs(
                session_id=_PARENT,
                boundaries=["run_started", "run_completed", "run_started", "run_failed"],
            ),
        )

        snapshot = await _observer(root=layout.root).load_session_progress(row=_parent_row(status="failed"))

        assert snapshot.final_read_complete is True

    async def test_non_run_event_after_latest_terminal_keeps_the_read_final(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A workflow_update appended after the run terminal does not reopen the run."""
        events = _runs(session_id=_PARENT, boundaries=["run_started", "run_completed"])
        events.append(
            build_history_event(session_id=_PARENT, sequence=99, kind="workflow_update", content="note")
        )
        layout.history(session_id=_PARENT, events=events)

        snapshot = await _observer(root=layout.root).load_session_progress(
            row=_parent_row(status="completed")
        )

        assert snapshot.final_read_complete is True

    async def test_failure_before_running_is_not_a_confirmed_pending_abort(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Only an abort qualifies; a pre-spawn failure without history keeps polling."""
        pending = ChildExecutionEvidenceDAO.pending(
            session_id="child-a", execution_id=_EXEC_A, dispatch_id=_DISPATCH
        )
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="failed", execution_id=_EXEC_A)])
        _terminal(layout=layout, evidence=pending, status="failed")

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(status="failed"))

        assert snapshot.final_read_complete is False

    async def test_terminal_child_that_ran_without_capture_is_not_a_pending_abort(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A child that reached running but never opened its capture keeps polling for history."""
        digest = layout.context(child="child-a", prompt="TASK", execution_id=_EXEC_A)
        running = ChildExecutionEvidenceDAO.pending(
            session_id="child-a", execution_id=_EXEC_A, dispatch_id=_DISPATCH
        ).running(stdout_identity=None, spawn_context_sha256=digest)
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="completed", execution_id=_EXEC_A)])
        _terminal(layout=layout, evidence=running)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(status="completed"))

        assert snapshot.entries == ()
        assert snapshot.final_read_complete is False

    async def test_terminal_abort_after_running_without_capture_is_not_a_pending_abort(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """An abort after running started (context written) is not a confirmed pending abort."""
        digest = layout.context(child="child-a", prompt="TASK", execution_id=_EXEC_A)
        running = ChildExecutionEvidenceDAO.pending(
            session_id="child-a", execution_id=_EXEC_A, dispatch_id=_DISPATCH
        ).running(stdout_identity=None, spawn_context_sha256=digest)
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="aborted", execution_id=_EXEC_A)])
        _terminal(layout=layout, evidence=running, status="aborted")

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(status="aborted"))

        assert snapshot.final_read_complete is False

    async def test_live_fallback_never_inherits_canonical_final(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """A running child without capture shows completed history labelled live, never final."""
        digest = layout.context(child="child-a", prompt="TASK", execution_id=_EXEC_A)
        layout.publish(
            evidence=ChildExecutionEvidenceDAO.pending(
                session_id="child-a", execution_id=_EXEC_A, dispatch_id=_DISPATCH
            ).running(stdout_identity=None, spawn_context_sha256=digest)
        )
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])
        layout.history(
            session_id="child-a",
            events=_runs(session_id="child-a", boundaries=["run_started", "run_completed"]),
        )

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row())

        assert snapshot.entries != ()
        assert snapshot.notice == "Live capture unavailable; showing session history."
        assert snapshot.final_read_complete is False


class TestUncoveredDecisionPoints:
    """Error and precedence branches pinned against the review's mutation survivors."""

    async def test_capture_read_error_is_unavailable_without_error_text(
        self, layout: WorkflowHistoryFiles, monkeypatch: pytest.MonkeyPatch, no_full_history: None
    ) -> None:
        """An OSError escaping the capture read becomes a fixed unavailable snapshot."""
        layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        layout.fleet(entries=[build_fleet_entry(child="child-a", execution_id=_EXEC_A)])

        def _fail(_tail: JsonlTail) -> list[bytes]:
            raise OSError("capture exploded: secret path")

        monkeypatch.setattr(JsonlTail, "read_new", _fail)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row())

        assert (snapshot.availability, snapshot.entries) == ("unavailable", ())
        assert snapshot.notice == "Progress unavailable; retrying."
        assert snapshot.final_read_complete is False

    async def test_symlinked_child_capture_dir_is_unavailable_and_unread(
        self, layout: WorkflowHistoryFiles, tmp_path: Path, no_full_history: None
    ) -> None:
        """A child directory reached through a symlink fails containment; nothing behind it is shown."""
        outside: Path = tmp_path / "outside-child"
        outside.mkdir()
        (outside / "stdout.jsonl").write_text(
            json.dumps({"kind": "text_delta", "delta": "PLANTED-OUTSIDE"}) + "\n", encoding="utf-8"
        )
        children: Path = layout.root / _PARENT / "children"
        children.mkdir(parents=True)
        (children / "child-a").symlink_to(outside, target_is_directory=True)

        snapshot = await _observer(root=layout.root).load_session_progress(row=_row(execution_id=""))

        assert (snapshot.availability, snapshot.entries) == ("unavailable", ())
        assert snapshot.notice == "Progress unavailable; retrying."
        assert "PLANTED" not in _text(snapshot=snapshot)

    async def test_verified_terminal_evidence_status_beats_running_fleet(
        self, layout: WorkflowHistoryFiles, no_full_history: None
    ) -> None:
        """Verified terminal evidence supplies the status even when the fleet still says running."""
        evidence = layout.running_child(child="child-a", execution_id=_EXEC_A, prompt="TASK")
        data: bytes = (
            SubAgentResultDAO(task_id="task", session_id="child-a", status="failed", answer="a" * (2 * _MIB))
            .model_dump_json()
            .encode()
        )
        (layout.child_dir(child="child-a") / "status.json").write_bytes(data)
        layout.publish(
            evidence=evidence.terminal(status="failed", status_sha256=hashlib.sha256(data).hexdigest())
        )
        layout.fleet(entries=[build_fleet_entry(child="child-a", status="running", execution_id=_EXEC_A)])

        child = (await _observer(root=layout.root).load_observation_group()).children[0]

        assert (child.execution_verified, child.status) == (True, "failed")

    async def test_symlinked_child_entry_is_not_listed_or_read(
        self,
        layout: WorkflowHistoryFiles,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        no_full_history: None,
    ) -> None:
        """A symlinked ``children/<name>`` entry is skipped and no file behind it is opened."""
        outside: Path = tmp_path / "outside-child"
        outside.mkdir()
        (outside / "spawn_context.json").write_text('{"prompt": "PLANTED"}', encoding="utf-8")
        layout.child_dir(child="real")
        (layout.root / _PARENT / "children" / "linked").symlink_to(outside, target_is_directory=True)
        opened: list[Path] = []
        real_read = _ObservationReader.read_bytes

        def _spy(reader: _ObservationReader, *, path: Path, max_bytes: int = 2 * _MIB) -> Optional[bytes]:
            opened.append(path)
            return real_read(reader, path=path, max_bytes=max_bytes)

        monkeypatch.setattr(_ObservationReader, "read_bytes", _spy)

        group = await _observer(root=layout.root).load_observation_group()

        assert [child.session_id for child in group.children] == ["real"]
        assert opened and all("linked" not in path.parts for path in opened)
        assert all("PLANTED" not in child.task_text for child in group.children)


class TestModernGroupScale:
    """Modern children verify against the group's single bounded index decode."""

    async def test_two_thousand_modern_children_verify_with_one_index_decode(
        self, layout: WorkflowHistoryFiles, monkeypatch: pytest.MonkeyPatch, no_full_history: None
    ) -> None:
        """All 2,000 modern children verify; the execution index is decoded exactly once per poll."""
        # Writing the fixture files syncs 4,000 times, which on a busy disk exceeds the test
        # timeout. Durability is not the subject here, so the files stay real but unsynced.
        monkeypatch.setattr(os, "fsync", lambda _descriptor: None)
        execution_ids: dict[str, str] = {
            f"c{index:04d}": f"{index:08x}-0000-4000-8000-000000000000" for index in range(2_000)
        }
        for child, execution_id in execution_ids.items():
            layout.running_child(child=child, execution_id=execution_id, prompt=f"task {child}")
        layout.fleet(
            entries=[build_fleet_entry(child=child, execution_id=eid) for child, eid in execution_ids.items()]
        )
        decodes: list[int] = []
        real_decode = ExecutionIndexDAO.model_validate_json

        def _counting(data: object, *args: object, **kwargs: object) -> ExecutionIndexDAO:
            decodes.append(1)
            return real_decode(data, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(ExecutionIndexDAO, "model_validate_json", _counting)

        group = await _observer(root=layout.root).load_observation_group()

        assert group.availability == "available"
        assert len(group.children) == 2_000
        assert all(child.execution_verified for child in group.children)
        assert all(child.task_text_complete for child in group.children)
        assert len(decodes) == 1


@pytest.mark.parametrize(
    ("boundaries", "complete"),
    [
        (["run_started", "run_completed"], True),
        (["run_started", "run_completed", "run_started"], False),
        ([], False),
    ],
)
async def test_group_completion_follows_the_newest_run_boundary(
    layout: WorkflowHistoryFiles, no_full_history: None, boundaries: list[str], complete: bool
) -> None:
    """A resumed parent with an earlier run's terminal record is not a complete workflow."""
    layout.history(session_id=_PARENT, events=_runs(session_id=_PARENT, boundaries=boundaries))

    group = await _observer(root=layout.root).load_observation_group()

    assert group.is_complete is complete


async def test_tagged_summary_wins_over_complete_context(tmp_path: Path) -> None:
    """Matching fleet label wins while exact original detail remains read-only."""
    layout = WorkflowHistoryFiles(root=tmp_path)
    prompt = "Read AGENTS.md.\nTask: Review different legacy instructions\nDo not commit."
    label = "Compare [branch] naming rules with repository policy"
    layout.running_child(child="summary-child", execution_id=_EXEC_A, prompt=prompt)
    layout.fleet(
        entries=[
            SubAgentStatusDAO(
                task_id="task",
                session_id="summary-child",
                status="running",
                execution_id=_EXEC_A,
                prompt_preview="Task summary v1: " + label,
            )
        ]
    )
    loader = WorkflowVisualizerLoader(
        config=WorkflowVisualizerConfigDAO(session_reference=_PARENT, follow=False),
        store=FilesystemSessionHistoryStore(root=tmp_path),
    )
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    group = await loader.load_observation_group()
    child = next(child for child in group.children if child.session_id == "summary-child")
    assert child.task_summary == label
    assert child.task_text == prompt
    assert child.task_text_complete is True
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


# ---------------------------------------------------------------------------
# Feature 124: resolving, orchestrator status, rows, error output
# ---------------------------------------------------------------------------


def _loader_for(*, root: Path, session_reference: str) -> WorkflowVisualizerLoader:
    """Build a loader over a real store for a session id or name."""
    return WorkflowVisualizerLoader(
        config=WorkflowVisualizerConfigDAO(session_reference=session_reference, follow=False),
        store=FilesystemSessionHistoryStore(root=root),
    )


class TestSessionResolution:
    """``load`` turns the reference into one session, or says that it names none."""

    @pytest.mark.parametrize("session_reference", [_PARENT, "Nightly  Build"])
    async def test_load_resolves_a_session_id_or_name(
        self, layout: WorkflowHistoryFiles, session_reference: str
    ) -> None:
        """The loader reports a resolved session only after ``load`` found it."""
        layout.session_metadata(session_name="nightly build")
        loader = _loader_for(root=layout.root, session_reference=session_reference)
        resolved_before: bool = loader.is_session_resolved

        data = await loader.load()

        assert (resolved_before, loader.is_session_resolved) == (False, True)
        assert data.parent_session_id == _PARENT

    async def test_unknown_reference_keeps_the_stores_text(self, layout: WorkflowHistoryFiles) -> None:
        """An unknown reference is still a ValueError, worded by the store."""
        loader = _loader_for(root=layout.root, session_reference="nope")

        with pytest.raises(WorkflowSessionNotFoundError, match="^unknown session reference: nope$") as raised:
            await loader.load()

        assert isinstance(raised.value, ValueError)
        assert loader.is_session_resolved is False

    async def test_ambiguous_name_is_not_found(self, layout: WorkflowHistoryFiles) -> None:
        """A name two sessions share names no single session."""
        layout.session_metadata(session_name="twin")
        layout.session_metadata(session_id="parent-2", session_name="twin")

        with pytest.raises(WorkflowSessionNotFoundError, match="^ambiguous session reference: twin"):
            await _loader_for(root=layout.root, session_reference="twin").load()

    async def test_session_stays_resolved_when_its_history_is_damaged(
        self, layout: WorkflowHistoryFiles
    ) -> None:
        """A damaged event log fails the first load, but the session is known from then on."""
        layout.session_metadata()
        events: list[SessionHistoryEventDAO] = [
            build_history_event(session_id=_PARENT, sequence=1, kind="run_started"),
            build_history_event(session_id=_PARENT, sequence=2, kind="run_completed"),
        ]
        events_path: Path = layout.history(session_id=_PARENT, events=events)
        events_path.write_bytes(b"{damaged\n" + events_path.read_bytes())
        loader = _loader_for(root=layout.root, session_reference=_PARENT)

        with pytest.raises(ValueError) as raised:
            await loader.load()

        assert not isinstance(raised.value, WorkflowSessionNotFoundError)
        assert loader.is_session_resolved is True


@pytest.mark.parametrize(
    ("orchestrator", "boundaries", "expected"),
    [
        (OrchestratorNodeDAO(session_id=_PARENT, state="aborted"), ["run_completed"], "aborted"),
        (OrchestratorNodeDAO(session_id=_PARENT, state="running"), ["run_failed"], "running"),
        (OrchestratorNodeDAO(session_id=_PARENT), ["run_started", "run_completed"], "completed"),
        (None, ["run_started", "run_completed"], "completed"),
        (None, ["run_started", "run_failed"], "failed"),
        (None, ["run_started", "run_aborted"], "aborted"),
        (None, ["run_completed", "run_started"], "running"),
        (None, [], "running"),
    ],
)
def test_orchestrator_status(
    orchestrator: Optional[OrchestratorNodeDAO], boundaries: list[str], expected: str
) -> None:
    """The self-reported state wins; without one the newest run event decides."""
    events: list[SessionHistoryEventDAO] = _runs(session_id=_PARENT, boundaries=boundaries)
    events.append(build_history_event(session_id=_PARENT, sequence=99, kind="user_message", content="later"))

    data = WorkflowDataDAO(parent_session_id=_PARENT, parent_events=events, orchestrator=orchestrator)

    assert data.orchestrator_status == expected


@pytest.mark.parametrize("workflow_id", [None, "workflow-1"])
def test_child_builds_its_session_row(workflow_id: Optional[str]) -> None:
    """A child's row carries its identity, status and task, in any workflow or none."""
    child = ChildSessionSummaryDAO(
        session_id="child-a",
        task_id="task-a",
        status="failed",
        execution_id=_EXEC_A,
        dispatch_id=_DISPATCH,
        task_text="Run the e2e suite",
        task_summary="Run e2e",
        task_text_complete=True,
    )

    row = child.build_session_row(orchestrator_session_id=_PARENT, workflow_id=workflow_id)

    assert row == WorkflowSessionRowDAO(
        key=WorkflowSessionKeyDAO(orchestrator_session_id=_PARENT, session_id="child-a"),
        workflow_id=workflow_id,
        task_id="task-a",
        role="child",
        execution_id=_EXEC_A,
        dispatch_id=_DISPATCH,
        status="failed",
        task_text="Run the e2e suite",
        task_summary="Run e2e",
        task_text_complete=True,
    )


_STDERR_TEXT: str = '{"event": "headless_session_started"}\nTraceback: [bold]boom[/bold]\n'
_STDERR_LINES: list[str] = ['{"event": "headless_session_started"}', "Traceback: [bold]boom[/bold]"]


@pytest.mark.parametrize("session_id", [_PARENT, "child-a"], ids=["orchestrator", "sub-agent"])
class TestErrorOutput:
    """Both kinds of agent report whether they wrote error output."""

    @pytest.mark.parametrize(
        ("text", "has_capture", "has_error_output"),
        [(_STDERR_TEXT, True, True), ("", True, False), (None, False, False)],
        ids=["content", "empty", "missing"],
    )
    async def test_has_error_output_needs_content(
        self,
        layout: WorkflowHistoryFiles,
        session_id: str,
        text: Optional[str],
        has_capture: bool,
        has_error_output: bool,
    ) -> None:
        """An empty stderr file is a capture without error output; a missing file is neither."""
        layout.child_dir(child="child-a")
        layout.child_dir(child="child-b")
        if text is not None:
            layout.error_output(session_id=session_id, text=text)

        data = await _observer(root=layout.root).load_observation_group()

        assert data.orchestrator is not None
        agents: dict[str, ChildSessionSummaryDAO | OrchestratorNodeDAO] = {
            agent.session_id: agent for agent in (data.orchestrator, *data.children)
        }
        assert agents[session_id].has_stderr_capture is has_capture
        assert agents[session_id].has_error_output is has_error_output
        assert not any(agent.has_error_output for other_id, agent in agents.items() if other_id != session_id)


class TestLoadNodeStderrLines:
    """``load_node_stderr_lines`` reads the agent's own capture, literally and in order."""

    @pytest.mark.parametrize("session_id", [_PARENT, "child-a"], ids=["orchestrator", "sub-agent"])
    def test_returns_the_agents_own_lines(self, layout: WorkflowHistoryFiles, session_id: str) -> None:
        """Each kind of agent has its own file; the other agent's lines never appear."""
        other_id: str = "child-a" if session_id == _PARENT else _PARENT
        layout.error_output(session_id=session_id, text=_STDERR_TEXT)
        layout.error_output(session_id=other_id, text="another agent\n")

        lines = _observer(root=layout.root).load_node_stderr_lines(
            parent_session_id=_PARENT, session_id=session_id
        )

        assert lines == _STDERR_LINES

    @pytest.mark.parametrize("session_id", [_PARENT, "child-a"], ids=["orchestrator", "sub-agent"])
    def test_missing_file_has_no_lines(self, layout: WorkflowHistoryFiles, session_id: str) -> None:
        """An agent without a capture has no error output, and reading it raises nothing."""
        lines = _observer(root=layout.root).load_node_stderr_lines(
            parent_session_id=_PARENT, session_id=session_id
        )

        assert lines == []


class TestOrchestratorNode:
    """The orchestrator node copies the self-report of a detached run."""

    @pytest.mark.parametrize(("state", "exit_code"), [("failed", 7), ("completed", 0), ("running", None)])
    async def test_exit_code_comes_from_the_self_report(
        self, layout: WorkflowHistoryFiles, state: OrchestratorRunState, exit_code: Optional[int]
    ) -> None:
        """An ended orchestrator reports its exit code; a running one has none."""
        layout.orchestrator_status(state=state, exit_code=exit_code, phase="streaming")

        data = await _observer(root=layout.root).load_observation_group()

        assert data.orchestrator is not None
        assert (data.orchestrator.state, data.orchestrator.exit_code) == (state, exit_code)
        assert data.orchestrator.phase == "streaming"

    async def test_attached_orchestrator_has_no_exit_code(self, layout: WorkflowHistoryFiles) -> None:
        """Without orchestrator.json the state is unknown and there is no exit code."""
        data = await _observer(root=layout.root).load_observation_group()

        assert data.orchestrator is not None
        assert (data.orchestrator.state, data.orchestrator.exit_code) == ("unknown", None)


async def test_recorded_launch_data_is_read_for_both_kinds_of_agent(layout: WorkflowHistoryFiles) -> None:
    """The loader reads back every launch value recorded for an orchestrator and a sub-agent."""
    layout.orchestrator_context(user_prompt="Ship it", system_prompt="You lead.", model="model-a")
    layout.context(
        child="child-a",
        prompt="Run e2e",
        task_id="task-7",
        system_prompt="You test.",
        inactivity_timeout_seconds=7200.0,
        model="model-b",
        reasoning_level="high",
        cwd="/work",
    )
    loader = _observer(root=layout.root)

    data = await loader.load_observation_group()
    spawn_context = loader.load_spawn_context(parent_session_id=_PARENT, child_session_id="child-a")

    assert data.orchestrator_context is not None and spawn_context is not None
    assert data.orchestrator_context.model_dump(exclude={"recorded_at"}) == {
        "user_prompt": "Ship it",
        "system_prompt": "You lead.",
        "model": "model-a",
    }
    assert spawn_context.model_dump(exclude={"recorded_at"}) == {
        "task_id": "task-7",
        "prompt": "Run e2e",
        "model": "model-b",
        "reasoning_level": "high",
        "cwd": "/work",
        "inactivity_timeout_seconds": 7200.0,
        "system_prompt": "You test.",
    }


# ---------------------------------------------------------------------------
# Config, resolving, child discovery and launch files (sub-specs 53.a.5, 54.a.4)
# ---------------------------------------------------------------------------


def _config(
    *,
    session_reference: str = "session-abc",
    follow: bool = False,
    refresh_seconds: float = 1.0,
) -> WorkflowVisualizerConfigDAO:
    """Build a visualizer config for tests.

    Args:
        session_reference (str): Session id or name to inspect.
        follow (bool): Follow mode flag.
        refresh_seconds (float): Polling cadence.

    Returns:
        WorkflowVisualizerConfigDAO: Config DAO.
    """
    return WorkflowVisualizerConfigDAO(
        session_reference=session_reference,
        follow=follow,
        refresh_seconds=refresh_seconds,
    )


def _event(
    *,
    kind: str = "user_message",
    metadata: Optional[dict] = None,
    session_id: str = "parent-session",
) -> SessionHistoryEventDAO:
    """Build a minimal session history event.

    Args:
        kind (str): Event kind.
        metadata (Optional[dict]): Payload metadata.
        session_id (str): Owning session id.

    Returns:
        SessionHistoryEventDAO: Test event.
    """
    payload = SessionHistoryEventPayloadDAO(
        metadata=metadata or {},
    )
    return SessionHistoryEventDAO(
        session_id=session_id,
        turn_id=str(uuid4()),
        kind=kind,  # type: ignore[arg-type]
        payload=payload,
    )


def _spawned_event(*, child_id: str, task_id: str = "task-1") -> SessionHistoryEventDAO:
    """Build a ``sub_agent_spawned`` event.

    Args:
        child_id (str): Child session id.
        task_id (str): Pool task id.

    Returns:
        SessionHistoryEventDAO: Spawned event.
    """
    return _event(
        kind="sub_agent_spawned",
        metadata={"sub_agent_id": child_id, "task_id": task_id},
    )


def _completed_event(
    *,
    child_id: str,
    terminal_kind: str = "sub_agent_completed",
) -> SessionHistoryEventDAO:
    """Build a ``sub_agent_completed`` event.

    Args:
        child_id (str): Child session id.
        terminal_kind (str): Terminal kind stored in metadata.

    Returns:
        SessionHistoryEventDAO: Completed event.
    """
    return _event(
        kind="sub_agent_completed",
        metadata={"sub_agent_id": child_id, "terminal_kind": terminal_kind},
    )


def _mock_store(
    *,
    resolved_id: str = "parent-session",
    events: Optional[list[SessionHistoryEventDAO]] = None,
    metadata: Optional[SessionHistoryMetadataDAO] = None,
    child_exists: bool = False,
    root: Optional[Path] = None,
) -> MagicMock:
    """Build a mock ``FilesystemSessionHistoryStore`` for unit tests.

    Args:
        resolved_id (str): Value returned by ``resolve_session_reference``.
        events (Optional[list[SessionHistoryEventDAO]]): Events to return.
        metadata (Optional[SessionHistoryMetadataDAO]): Metadata to return.
        child_exists (bool): Return value for ``session_exists``.
        root (Optional[Path]): Store root for capture-file probing.

    Returns:
        MagicMock: Configured mock store.
    """
    store = MagicMock()
    store.resolve_session_reference = AsyncMock(return_value=resolved_id)
    store.read_metadata = AsyncMock(return_value=metadata)
    store.load_events = AsyncMock(return_value=events or [])
    store.session_exists = AsyncMock(return_value=child_exists)
    store.root = root or Path("/tmp/test-store")
    return store


def _observation_loader(*, root: Path, parent: str = "parent-x") -> WorkflowVisualizerLoader:
    """Build a loader over a real store that observes ``parent`` by exact id."""
    return WorkflowVisualizerLoader(
        config=_config(session_reference=parent),
        store=FilesystemSessionHistoryStore(root=root),
    )


class TestWorkflowVisualizerConfigDAO:
    """Config DAO construction and defaults."""

    def test_defaults_are_set_correctly(self) -> None:
        """follow defaults True, refresh_seconds 2.0."""
        cfg = WorkflowVisualizerConfigDAO(session_reference="abc")

        assert cfg.follow is True
        assert cfg.refresh_seconds == 2.0

    def test_all_fields_set_explicitly(self) -> None:
        """All fields accepted and stored."""
        cfg = WorkflowVisualizerConfigDAO(
            session_reference="my-ref",
            follow=False,
            refresh_seconds=2.5,
        )

        assert cfg.session_reference == "my-ref"
        assert cfg.follow is False
        assert cfg.refresh_seconds == 2.5


class TestWorkflowVisualizerLoaderResolveParentSessionId:
    """Session reference resolution."""

    @pytest.mark.asyncio
    async def test_resolves_session_reference_via_store(self) -> None:
        """Passes ``config.session_reference`` to the store."""
        store = _mock_store(resolved_id="canonical-uuid")
        loader = WorkflowVisualizerLoader(
            config=_config(session_reference="my-name"),
            store=store,
        )

        result: str = await loader._resolve_parent_session_id()

        store.resolve_session_reference.assert_called_once_with(
            reference="my-name",
        )
        assert result == "canonical-uuid"

    @pytest.mark.asyncio
    async def test_passes_id_reference_directly(self) -> None:
        """When passed a uuid reference, the store receives it unchanged."""
        the_id: str = str(uuid4())
        store = _mock_store(resolved_id=the_id)
        loader = WorkflowVisualizerLoader(
            config=_config(session_reference=the_id),
            store=store,
        )

        result: str = await loader._resolve_parent_session_id()

        assert result == the_id


class TestDiscoverChildrenFromEvents:
    """Child discovery from history events."""

    def _loader(
        self,
        *,
        store: Optional[MagicMock] = None,
    ) -> WorkflowVisualizerLoader:
        return WorkflowVisualizerLoader(
            config=_config(),
            store=store or _mock_store(),
        )

    def test_discovers_child_from_spawned_event(self) -> None:
        """A sub_agent_spawned event yields one ChildSessionSummaryDAO."""
        loader = self._loader()
        child_id: str = str(uuid4())
        events: list[SessionHistoryEventDAO] = [
            _spawned_event(child_id=child_id, task_id="t-1"),
        ]

        result: list[ChildSessionSummaryDAO] = loader._discover_children_from_events(
            parent_session_id="parent",
            parent_events=events,
        )

        assert len(result) == 1
        assert result[0].session_id == child_id
        assert result[0].task_id == "t-1"
        assert result[0].status == "running"

    def test_completed_event_updates_status(self) -> None:
        """A sub_agent_completed event transitions child status to completed."""
        loader = self._loader()
        child_id: str = str(uuid4())
        events: list[SessionHistoryEventDAO] = [
            _spawned_event(child_id=child_id),
            _completed_event(child_id=child_id, terminal_kind="sub_agent_completed"),
        ]

        result: list[ChildSessionSummaryDAO] = loader._discover_children_from_events(
            parent_session_id="parent",
            parent_events=events,
        )

        assert result[0].status == "completed"

    def test_failed_terminal_kind_maps_to_failed_status(self) -> None:
        """terminal_kind sub_agent_failed yields status failed."""
        loader = self._loader()
        child_id: str = str(uuid4())
        events: list[SessionHistoryEventDAO] = [
            _spawned_event(child_id=child_id),
            _completed_event(child_id=child_id, terminal_kind="sub_agent_failed"),
        ]

        result: list[ChildSessionSummaryDAO] = loader._discover_children_from_events(
            parent_session_id="parent",
            parent_events=events,
        )

        assert result[0].status == "failed"

    def test_aborted_terminal_kind_maps_to_aborted_status(self) -> None:
        """terminal_kind sub_agent_aborted yields status aborted."""
        loader = self._loader()
        child_id: str = str(uuid4())
        events: list[SessionHistoryEventDAO] = [
            _spawned_event(child_id=child_id),
            _completed_event(child_id=child_id, terminal_kind="sub_agent_aborted"),
        ]

        result: list[ChildSessionSummaryDAO] = loader._discover_children_from_events(
            parent_session_id="parent",
            parent_events=events,
        )

        assert result[0].status == "aborted"

    def test_completed_without_prior_spawned_is_ignored(self) -> None:
        """A completed event without a matching spawned entry does not create a ghost child."""
        loader = self._loader()
        events: list[SessionHistoryEventDAO] = [
            _completed_event(child_id="orphan-child"),
        ]

        result: list[ChildSessionSummaryDAO] = loader._discover_children_from_events(
            parent_session_id="parent",
            parent_events=events,
        )

        assert result == []

    def test_duplicate_spawned_events_only_yield_one_entry(self) -> None:
        """Duplicate sub_agent_spawned for the same child id produces one entry."""
        loader = self._loader()
        child_id: str = str(uuid4())
        events: list[SessionHistoryEventDAO] = [
            _spawned_event(child_id=child_id),
            _spawned_event(child_id=child_id),
        ]

        result: list[ChildSessionSummaryDAO] = loader._discover_children_from_events(
            parent_session_id="parent",
            parent_events=events,
        )

        assert len(result) == 1


class TestChildDirectoryDiscovery:
    """Directory-only children come from the bounded ``children/`` scan of the group."""

    async def test_returns_no_children_when_children_dir_missing(self, tmp_path: Path) -> None:
        """No children/ directory → an available group with no children."""
        (tmp_path / "parent-x").mkdir()

        group: WorkflowDataDAO = await _observation_loader(root=tmp_path).load_observation_group()

        assert (group.availability, group.children) == ("available", [])

    async def test_lists_capture_directories_sorted(self, tmp_path: Path) -> None:
        """Each child capture directory becomes one summary, sorted by name."""
        for child_id in ("child-b", "child-a"):
            (tmp_path / "parent-x" / "children" / child_id).mkdir(parents=True)

        group: WorkflowDataDAO = await _observation_loader(root=tmp_path).load_observation_group()

        assert [child.session_id for child in group.children] == ["child-a", "child-b"]

    async def test_capture_presence_flags_follow_files(self, tmp_path: Path) -> None:
        """Legacy capture flags are set only when the capture files exist."""
        with_files: Path = tmp_path / "parent-x" / "children" / "child-a"
        with_files.mkdir(parents=True)
        (with_files / "stdout.jsonl").write_text("", encoding="utf-8")
        (with_files / "stderr.jsonl").write_text("", encoding="utf-8")
        (tmp_path / "parent-x" / "children" / "child-b").mkdir()

        group: WorkflowDataDAO = await _observation_loader(root=tmp_path).load_observation_group()

        flags = [(child.has_stdout_capture, child.has_stderr_capture) for child in group.children]
        assert flags == [(True, True), (False, False)]

    def test_child_names_skip_symlinks_files_and_unsafe_names(self, tmp_path: Path) -> None:
        """Only real subdirectories with safe identifiers are child names."""
        children: Path = tmp_path / "parent-x" / "children"
        (children / "real").mkdir(parents=True)
        (children / "plain-file").write_text("", encoding="utf-8")
        (children / "bad name").mkdir()
        (children / "linked").symlink_to(children / "real", target_is_directory=True)

        names = _ObservationReader(root=tmp_path).child_names(directory=children)

        assert names == ("real",)

    def test_child_names_refuse_more_than_the_limit(self, tmp_path: Path) -> None:
        """More than 2,000 entries raise instead of returning a truncated list."""
        children: Path = tmp_path / "parent-x" / "children"
        for index in range(2_001):
            (children / f"c{index:04d}").mkdir(parents=True)

        with pytest.raises(_ObservationLimitError):
            _ObservationReader(root=tmp_path).child_names(directory=children)


class TestMergeChildDiscoveries:
    """Deduplication and merge order for child summaries."""

    def test_event_entries_precede_directory_only_entries(self) -> None:
        """Event-derived summaries appear before capture-dir-only extras."""
        evt_child = ChildSessionSummaryDAO(session_id="from-event", status="completed")
        dir_child = ChildSessionSummaryDAO(session_id="from-dir", status="running")

        result: list[ChildSessionSummaryDAO] = WorkflowVisualizerLoader._merge_child_discoveries(
            from_events=[evt_child],
            from_dirs=[dir_child],
        )

        assert result[0].session_id == "from-event"
        assert result[1].session_id == "from-dir"

    def test_directory_entry_already_in_events_is_deduplicated(self) -> None:
        """A capture-dir entry whose id already came from events is not duplicated."""
        shared = ChildSessionSummaryDAO(session_id="shared-id", status="completed")
        dir_duplicate = ChildSessionSummaryDAO(session_id="shared-id", status="running")

        result: list[ChildSessionSummaryDAO] = WorkflowVisualizerLoader._merge_child_discoveries(
            from_events=[shared],
            from_dirs=[dir_duplicate],
        )

        assert len(result) == 1
        assert result[0].status == "completed"


class TestDetectWorkflowComplete:
    """Terminal event detection."""

    def test_run_completed_event_is_terminal(self) -> None:
        """A run_completed event marks the workflow as complete."""
        events: list[SessionHistoryEventDAO] = [
            _event(kind="user_message"),
            _event(kind="run_completed"),
        ]

        result: bool = WorkflowVisualizerLoader._detect_workflow_complete(
            events=events,
        )

        assert result is True

    def test_run_failed_event_is_terminal(self) -> None:
        """A run_failed event marks the workflow as complete."""
        events: list[SessionHistoryEventDAO] = [
            _event(kind="run_failed"),
        ]

        result: bool = WorkflowVisualizerLoader._detect_workflow_complete(
            events=events,
        )

        assert result is True

    def test_no_terminal_event_returns_false(self) -> None:
        """Only non-terminal events → workflow still growing."""
        events: list[SessionHistoryEventDAO] = [
            _event(kind="user_message"),
            _event(kind="sub_agent_spawned"),
        ]

        result: bool = WorkflowVisualizerLoader._detect_workflow_complete(
            events=events,
        )

        assert result is False

    def test_empty_events_returns_false(self) -> None:
        """Empty event list → workflow not complete."""
        result: bool = WorkflowVisualizerLoader._detect_workflow_complete(
            events=[],
        )

        assert result is False


class TestWorkflowVisualizerLoaderLoad:
    """Integration-level ``load()`` tests."""

    @pytest.mark.asyncio
    async def test_load_returns_workflow_data_dao(self) -> None:
        """``load()`` returns a fully constructed WorkflowDataDAO."""
        store = _mock_store(resolved_id="parent-id", events=[])
        loader = WorkflowVisualizerLoader(config=_config(), store=store)

        result: WorkflowDataDAO = await loader.load()

        assert isinstance(result, WorkflowDataDAO)
        assert result.parent_session_id == "parent-id"

    @pytest.mark.asyncio
    async def test_load_marks_complete_when_terminal_event_present(self) -> None:
        """Workflow is complete when run_completed is in the event log."""
        events: list[SessionHistoryEventDAO] = [
            _event(kind="run_completed"),
        ]
        store = _mock_store(resolved_id="p", events=events)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)

        result: WorkflowDataDAO = await loader.load()

        assert result.is_complete is True

    @pytest.mark.asyncio
    async def test_load_still_growing_when_no_terminal_event(self) -> None:
        """Workflow is not complete when no terminal event exists."""
        events: list[SessionHistoryEventDAO] = [
            _event(kind="user_message"),
            _spawned_event(child_id="child-1"),
        ]
        store = _mock_store(resolved_id="p", events=events)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)

        result: WorkflowDataDAO = await loader.load()

        assert result.is_complete is False

    @pytest.mark.asyncio
    async def test_load_discovers_children_from_events(self) -> None:
        """Children discovered from spawned events appear in the result."""
        child_id: str = str(uuid4())
        events: list[SessionHistoryEventDAO] = [
            _spawned_event(child_id=child_id, task_id="t-99"),
        ]
        store = _mock_store(resolved_id="p", events=events)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)

        result: WorkflowDataDAO = await loader.load()

        assert len(result.children) == 1
        assert result.children[0].session_id == child_id
        assert result.children[0].task_id == "t-99"


class TestLoadOrchestratorContext:
    """``load_orchestrator_context`` reads and parses orchestrator_context.json."""

    def test_returns_dao_when_file_exists(self, tmp_path: Path) -> None:
        """Returns a populated DAO when the capture file is present and valid."""
        from src.agents.slo_agent.orchestrator.context_dao import OrchestratorContextDAO

        sid = "test-session"
        session_dir = tmp_path / sid
        session_dir.mkdir()
        dao = OrchestratorContextDAO.build(
            system_prompt="sys",
            user_prompt="go",
            model="claude-sonnet-4-6",
        )
        (session_dir / "orchestrator_context.json").write_bytes(dao.model_dump_json().encode())

        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        result = loader.load_orchestrator_context(parent_session_id=sid)

        assert result is not None
        assert result.system_prompt == "sys"
        assert result.user_prompt == "go"

    def test_returns_none_when_file_absent(self, tmp_path: Path) -> None:
        """Returns None gracefully when orchestrator_context.json does not exist."""
        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        result = loader.load_orchestrator_context(parent_session_id="no-such-session")
        assert result is None

    def test_returns_none_on_invalid_json(self, tmp_path: Path) -> None:
        """Returns None when the capture file contains invalid JSON."""
        sid = "bad-session"
        session_dir = tmp_path / sid
        session_dir.mkdir()
        (session_dir / "orchestrator_context.json").write_bytes(b"not-json")

        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        result = loader.load_orchestrator_context(parent_session_id=sid)
        assert result is None


class TestChildCapturePath:
    """Child capture-path delegation."""

    def test_delegates_child_directory_to_orchestration_layout(self, tmp_path: Path) -> None:
        """Child capture paths use the shared orchestration layout vocabulary."""
        store: MagicMock = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        canonical_dir: Path = tmp_path / "parent" / "children" / "child"

        with patch(
            "src.tui.workflow_visualizer_loader.OrchestrationLayout.child_capture_dir",
            return_value=canonical_dir,
        ) as child_capture_dir:
            path: Path = loader._child_capture_path(
                parent_session_id="parent",
                child_session_id="child",
                filename="stdout.jsonl",
            )

        assert path == canonical_dir / "stdout.jsonl"
        child_capture_dir.assert_called_once_with(
            history_root=tmp_path,
            parent_session_id="parent",
            child_session_id="child",
        )

    async def test_discovery_delegates_children_directory_to_orchestration_layout(
        self, tmp_path: Path
    ) -> None:
        """Group discovery uses the shared children-directory vocabulary."""
        (tmp_path / "parent").mkdir()
        loader = _observation_loader(root=tmp_path, parent="parent")
        canonical_dir: Path = tmp_path / "canonical-children"

        with patch(
            "src.tui.workflow_visualizer_loader.OrchestrationLayout.children_dir",
            return_value=canonical_dir,
        ) as children_dir:
            group: WorkflowDataDAO = await loader.load_observation_group()

        assert group.children == []
        children_dir.assert_called_once_with(
            history_root=tmp_path,
            parent_session_id="parent",
        )


class TestLoadSpawnContext:
    """``load_spawn_context`` reads and parses child spawn_context.json."""

    def test_returns_dao_when_file_exists(self, tmp_path: Path) -> None:
        """Returns a populated SpawnContextDAO when the capture file is present."""
        from src.agents.slo_agent.orchestrator.context_dao import SpawnContextDAO

        parent = "p-session"
        child = "c-session"
        child_dir = tmp_path / parent / "children" / child
        child_dir.mkdir(parents=True)
        dao = SpawnContextDAO.build(
            task_id="t1",
            prompt="Do the thing.",
            system_prompt="child-sys",
            inactivity_timeout_seconds=120.0,
            model=None,
            reasoning_level=None,
            cwd=None,
        )
        (child_dir / "spawn_context.json").write_bytes(dao.model_dump_json().encode())

        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        result = loader.load_spawn_context(
            parent_session_id=parent,
            child_session_id=child,
        )

        assert result is not None
        assert result.task_id == "t1"
        assert result.prompt == "Do the thing."

    def test_returns_none_when_file_absent(self, tmp_path: Path) -> None:
        """Returns None gracefully when spawn_context.json does not exist."""
        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        result = loader.load_spawn_context(
            parent_session_id="p",
            child_session_id="c",
        )
        assert result is None

    def test_returns_none_on_invalid_json(self, tmp_path: Path) -> None:
        """Returns None when spawn_context.json contains invalid JSON."""
        parent = "p-bad"
        child = "c-bad"
        child_dir = tmp_path / parent / "children" / child
        child_dir.mkdir(parents=True)
        (child_dir / "spawn_context.json").write_bytes(b"not-valid-json")

        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        result = loader.load_spawn_context(
            parent_session_id=parent,
            child_session_id=child,
        )
        assert result is None


class TestBuildChildSummaryPromptPreview:
    """``_build_child_summary`` populates ``has_spawn_context`` and ``prompt_preview``."""

    def test_preview_short_prompt_no_ellipsis(self, tmp_path: Path) -> None:
        """Prompt shorter than 60 chars is used as-is without trailing ellipsis."""
        from src.agents.slo_agent.orchestrator.context_dao import SpawnContextDAO

        parent = "p"
        child = "c"
        child_dir = tmp_path / parent / "children" / child
        child_dir.mkdir(parents=True)
        dao = SpawnContextDAO.build(
            task_id="t1",
            prompt="Short prompt.",
            system_prompt="s",
            inactivity_timeout_seconds=60.0,
            model=None,
            reasoning_level=None,
            cwd=None,
        )
        (child_dir / "spawn_context.json").write_bytes(dao.model_dump_json().encode())

        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        summary = loader._build_child_summary(
            child_session_id=child,
            task_id=None,
            parent_session_id=parent,
            status="running",
        )

        assert summary.has_spawn_context is True
        assert summary.prompt_preview == "Short prompt."

    def test_preview_long_prompt_truncated_with_ellipsis(self, tmp_path: Path) -> None:
        """A long prompt uses the shared 150-code-point TaskPreview; the full task stays available."""
        from src.agents.slo_agent.orchestrator.context_dao import SpawnContextDAO

        parent = "p"
        child = "c"
        child_dir = tmp_path / parent / "children" / child
        child_dir.mkdir(parents=True)
        long_prompt = "x" * 200
        dao = SpawnContextDAO.build(
            task_id="t1",
            prompt=long_prompt,
            system_prompt="s",
            inactivity_timeout_seconds=60.0,
            model=None,
            reasoning_level=None,
            cwd=None,
        )
        (child_dir / "spawn_context.json").write_bytes(dao.model_dump_json().encode())

        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        summary = loader._build_child_summary(
            child_session_id=child,
            task_id=None,
            parent_session_id=parent,
            status="running",
        )

        assert summary.has_spawn_context is True
        assert summary.prompt_preview == "x" * 149 + "…"
        assert (summary.task_text, summary.task_text_complete) == (long_prompt, True)

    def test_no_spawn_context_has_empty_preview(self, tmp_path: Path) -> None:
        """When spawn_context.json is absent, flags and preview are default."""
        store = _mock_store(root=tmp_path)
        loader = WorkflowVisualizerLoader(config=_config(), store=store)
        summary = loader._build_child_summary(
            child_session_id="c",
            task_id=None,
            parent_session_id="p",
            status="running",
        )

        assert summary.has_spawn_context is False
        assert summary.prompt_preview == ""


class TestWorkflowDataDAOOrchestratorContext:
    """``WorkflowDataDAO`` carries the optional ``orchestrator_context`` field."""

    def test_defaults_to_none(self) -> None:
        """orchestrator_context is None by default."""
        dao = WorkflowDataDAO(parent_session_id="p")
        assert dao.orchestrator_context is None

    def test_stores_context_when_provided(self) -> None:
        """orchestrator_context is stored when supplied."""
        from src.agents.slo_agent.orchestrator.context_dao import OrchestratorContextDAO

        ctx = OrchestratorContextDAO.build(system_prompt="s", user_prompt="u", model=None)
        dao = WorkflowDataDAO(parent_session_id="p", orchestrator_context=ctx)
        assert dao.orchestrator_context is not None
        assert dao.orchestrator_context.system_prompt == "s"
