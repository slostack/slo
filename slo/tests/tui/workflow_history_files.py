"""Writers for the history files a workflow leaves on disk, shared by the visualizer tests (spec 124).

Every file is written below a temporary history root at the path and in the format
``WorkflowVisualizerLoader`` reads through a real ``FilesystemSessionHistoryStore``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Optional

from src.agents.slo_agent.history.dao import SessionHistoryEventDAO, SessionHistoryEventPayloadDAO
from src.agents.slo_agent.orchestrator.context_dao import SpawnContextDAO, dump_json_bytes
from src.agents.slo_agent.orchestrator.dao import (
    ChildExecutionEvidenceDAO,
    StdoutCaptureIdentityDAO,
    SubAgentStatusDAO,
)
from src.agents.slo_agent.orchestrator.fleet_store import FleetStore
from src.agents.slo_agent.orchestrator.layout import OrchestrationLayout

__all__ = [
    "DISPATCH_ID",
    "PARENT_SESSION_ID",
    "RUN_ID",
    "WorkflowHistoryFiles",
    "build_fleet_entry",
    "build_history_event",
]

PARENT_SESSION_ID: str = "parent-1"
"""Session id of the orchestrator every ``WorkflowHistoryFiles`` writes for."""

RUN_ID: str = "7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c0d"
"""Run that owns the execution index."""

DISPATCH_ID: str = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
"""Dispatch that admitted every running child."""


class WorkflowHistoryFiles:
    """Real temp-owned history layout for one parent orchestrator."""

    def __init__(self, *, root: Path) -> None:
        """Create the history root and parent session directory."""
        self.root: Path = root
        (root / PARENT_SESSION_ID).mkdir(parents=True, exist_ok=True)

    def child_dir(self, *, child: str) -> Path:
        """Return (and create) one child's capture directory."""
        path: Path = OrchestrationLayout.child_capture_dir(
            history_root=self.root, parent_session_id=PARENT_SESSION_ID, child_session_id=child
        )
        path.mkdir(parents=True, exist_ok=True)
        return path

    def fleet(self, *, entries: list[SubAgentStatusDAO], run_id: Optional[str] = RUN_ID) -> None:
        """Persist fleet.json and, for a run-bound writer, execution-index.v1.json."""
        FleetStore(history_root=self.root, orchestrator_session_id=PARENT_SESSION_ID, run_id=run_id).persist(
            entries=entries
        )

    def context(self, *, child: str, prompt: str, execution_id: str = "") -> str:
        """Write spawn_context.json and return the SHA-256 of its exact bytes."""
        data: bytes = dump_json_bytes(
            SpawnContextDAO.build(
                task_id="task",
                prompt=prompt,
                system_prompt="SYSTEM-PRIVATE",
                inactivity_timeout_seconds=1.0,
                model=None,
                reasoning_level=None,
                cwd=None,
                execution_id=execution_id,
            )
        )
        (self.child_dir(child=child) / "spawn_context.json").write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def capture(self, *, child: str, events: list[dict[str, object]]) -> StdoutCaptureIdentityDAO:
        """Write a child stdout capture and return its file identity."""
        path: Path = self.child_dir(child=child) / "stdout.jsonl"
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        status = os.stat(path)
        return StdoutCaptureIdentityDAO(device=status.st_dev, inode=status.st_ino)

    def publish(self, *, evidence: ChildExecutionEvidenceDAO) -> None:
        """Publish one child's execution.v1.json sibling."""
        FleetStore(
            history_root=self.root, orchestrator_session_id=PARENT_SESSION_ID, run_id=RUN_ID
        ).publish_execution(evidence=evidence)

    def running_child(self, *, child: str, execution_id: str, prompt: str) -> ChildExecutionEvidenceDAO:
        """Create verified running evidence with fresh context and capture."""
        digest: str = self.context(child=child, prompt=prompt, execution_id=execution_id)
        identity = self.capture(child=child, events=[{"kind": "text_delta", "delta": f"live-{child}"}])
        evidence = ChildExecutionEvidenceDAO.pending(
            session_id=child, execution_id=execution_id, dispatch_id=DISPATCH_ID
        ).running(stdout_identity=identity, spawn_context_sha256=digest)
        self.publish(evidence=evidence)
        return evidence

    def history(self, *, session_id: str, events: list[SessionHistoryEventDAO]) -> Path:
        """Write a canonical events.jsonl for one session."""
        session_dir: Path = self.root / session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        path: Path = session_dir / "events.jsonl"
        path.write_bytes(b"".join(event.model_dump_json().encode() + b"\n" for event in events))
        return path


def build_fleet_entry(
    *, child: str, status: str = "running", execution_id: str = "", preview: str = ""
) -> SubAgentStatusDAO:
    """Build one fleet entry."""
    return SubAgentStatusDAO(
        task_id=f"task-{child}",
        session_id=child,
        status=status,  # type: ignore[arg-type]
        execution_id=execution_id,
        prompt_preview=preview,
    )


def build_history_event(
    *, session_id: str, sequence: int, kind: str, **payload: object
) -> SessionHistoryEventDAO:
    """Build one canonical history event."""
    return SessionHistoryEventDAO(
        session_id=session_id,
        sequence=sequence,
        kind=kind,  # type: ignore[arg-type]
        payload=SessionHistoryEventPayloadDAO.model_validate(payload),
    )
