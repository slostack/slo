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

from src.agents.slo_agent.history.dao import (
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
    SessionHistoryMetadataDAO,
)
from src.agents.slo_agent.history.filesystem_store import normalize_session_name_key
from src.agents.slo_agent.orchestrator.context_dao import (
    OrchestratorContextDAO,
    SpawnContextDAO,
    dump_json_bytes,
)
from src.agents.slo_agent.orchestrator.dao import (
    ChildExecutionEvidenceDAO,
    OrchestratorRunState,
    OrchestratorStatusDAO,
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

    def context(
        self,
        *,
        child: str,
        prompt: str,
        execution_id: str = "",
        task_id: str = "task",
        system_prompt: str = "SYSTEM-PRIVATE",
        inactivity_timeout_seconds: float = 1.0,
        model: Optional[str] = None,
        reasoning_level: Optional[str] = None,
        cwd: Optional[str] = None,
    ) -> str:
        """Write spawn_context.json and return the SHA-256 of its exact bytes."""
        data: bytes = dump_json_bytes(
            SpawnContextDAO.build(
                task_id=task_id,
                prompt=prompt,
                system_prompt=system_prompt,
                inactivity_timeout_seconds=inactivity_timeout_seconds,
                model=model,
                reasoning_level=reasoning_level,
                cwd=cwd,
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

    def append_capture(self, *, child: str, events: list[dict[str, object]]) -> None:
        """Add events to a child's stdout capture, as a running child does.

        Args:
            child (str): Child whose capture already exists or starts now.
            events (list[dict[str, object]]): Stream events to append.
        """
        with (self.child_dir(child=child) / "stdout.jsonl").open(mode="a", encoding="utf-8") as capture:
            capture.writelines(json.dumps(event) + "\n" for event in events)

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

    def append_history(self, *, session_id: str, events: list[SessionHistoryEventDAO]) -> None:
        """Add events to a session's existing events.jsonl, as a running session does.

        Args:
            session_id (str): Session whose history grows.
            events (list[SessionHistoryEventDAO]): Events that follow the recorded ones.
        """
        with (self.root / session_id / "events.jsonl").open(mode="ab") as history:
            history.write(b"".join(event.model_dump_json().encode() + b"\n" for event in events))

    def error_output(self, *, session_id: str, text: str) -> Path:
        """Write one agent's captured stderr exactly as given and return its path.

        Args:
            session_id (str): ``PARENT_SESSION_ID`` for the orchestrator's ``stderr.log``;
                any other id names a sub-agent and its ``stderr.jsonl``.
            text (str): Complete file content; empty text writes an empty file.

        Returns:
            Path: The written capture file.
        """
        path: Path = (
            OrchestrationLayout.capture_path(
                history_root=self.root, session_id=PARENT_SESSION_ID, name="stderr.log"
            )
            if session_id == PARENT_SESSION_ID
            else self.child_dir(child=session_id) / "stderr.jsonl"
        )
        path.write_text(text, encoding="utf-8")
        return path

    def orchestrator_context(self, *, user_prompt: str, system_prompt: str, model: Optional[str]) -> Path:
        """Write the parent's orchestrator_context.json and return its path."""
        path: Path = self.root / PARENT_SESSION_ID / "orchestrator_context.json"
        path.write_bytes(
            dump_json_bytes(
                OrchestratorContextDAO.build(
                    system_prompt=system_prompt, user_prompt=user_prompt, model=model
                )
            )
        )
        return path

    def orchestrator_status(
        self,
        *,
        state: OrchestratorRunState,
        exit_code: Optional[int] = None,
        phase: str = "awaiting_provider_stream",
    ) -> Path:
        """Write the parent's orchestrator.json, which only a detached orchestrator has.

        Args:
            state (OrchestratorRunState): Self-reported state.
            exit_code (Optional[int], optional): Exit code of an ended run. Defaults to None.
            phase (str, optional): Heartbeat phase. Defaults to ``"awaiting_provider_stream"``.

        Returns:
            Path: The written status file.
        """
        path: Path = OrchestrationLayout.orchestrator_status_path(
            history_root=self.root, orchestrator_session_id=PARENT_SESSION_ID
        )
        path.write_bytes(
            dump_json_bytes(
                OrchestratorStatusDAO(
                    workflow_id="workflow-1",
                    orchestrator_session_id=PARENT_SESSION_ID,
                    pid=4242,
                    state=state,
                    phase=phase,
                    updated_at="2026-01-01T00:00:00+00:00",
                    exit_code=exit_code,
                )
            )
        )
        return path

    def session_metadata(
        self,
        *,
        session_id: str = PARENT_SESSION_ID,
        session_name: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> Path:
        """Write one session's session.json, which resolving a session id or name needs.

        Args:
            session_id (str, optional): Session described. Defaults to ``PARENT_SESSION_ID``.
            session_name (Optional[str], optional): Name the session is found by. Defaults to None.
            model_name (Optional[str], optional): Recorded model. Defaults to None.

        Returns:
            Path: The written metadata file.
        """
        session_dir: Path = OrchestrationLayout.session_dir(history_root=self.root, session_id=session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        metadata: SessionHistoryMetadataDAO = SessionHistoryMetadataDAO(
            session_id=session_id,
            workdir=self.root,
            model_name=model_name,
            session_name=session_name,
            session_name_key=(
                normalize_session_name_key(session_name=session_name) if session_name is not None else None
            ),
        )
        metadata_path: Path = session_dir / "session.json"
        metadata_path.write_text(metadata.model_dump_json(indent=2), encoding="utf-8")
        return metadata_path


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
