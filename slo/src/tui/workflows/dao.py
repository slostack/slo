"""Domain objects for the detached-workflow TUI receive path (spec 57.a.5).

Pure data and parsing/validation helpers: no Textual imports, no
filesystem access, no visualizer side effects. The app service in
``service.py`` consumes these objects; the renderer in ``renderer.py``
consumes the effect objects.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING, List, Literal, Optional, TypeAlias, cast, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from src.agents.slo_agent.history.dao import SidebarSessionDAO
from src.agents.slo_agent.history.transcript import TranscriptEntryDAO
from src.agents.slo_agent.orchestrator.dao import canonical_uuid, safe_identifier
from src.agents.slo_agent.orchestrator.workflow_registry import WorkflowState

if TYPE_CHECKING:  # Annotation only: this module stays free of runtime Textual imports.
    from textual.widgets import RichLog

__all__ = [
    "ChildAbortTargetDAO",
    "DetachedWorkflowUiEffect",
    "ENDED_ORCHESTRATOR_STATUSES",
    "ERROR_OUTPUT_TAG",
    "DetachedWorkflowUiEffectDAO",
    "HandleAdvanceOutcomeDAO",
    "LiveWorkflowLabelDAO",
    "ParsedFleetUpdateDAO",
    "ParsedLaunchResultDAO",
    "ParsedWorkflowLifecycleMessageDAO",
    "ProgressViewportDAO",
    "SessionProgressAvailability",
    "SessionProgressHeaderDAO",
    "SidebarMode",
    "SidebarPhase",
    "SidebarViewDAO",
    "SessionProgressSnapshotDAO",
    "RETAINED_BATCH_TAG",
    "SubAgentCountsDAO",
    "WorkflowLifecycleTarget",
    "WorkflowListGroupKeyDAO",
    "WorkflowListGroupDAO",
    "WorkflowListVisibilityOutcomeDAO",
    "WorkflowListVisibilityRequestDAO",
    "WorkflowSessionAvailability",
    "WorkflowSessionKeyDAO",
    "WorkflowSessionRole",
    "WorkflowSessionSource",
    "WorkflowSessionRowDAO",
    "WorkflowSessionSnapshotDAO",
    "workflow_lifecycle_target_for_kind",
    "parse_fleet_update_message",
    "parse_workflow_lifecycle_message",
    "parse_launch_workflow_result",
]

WorkflowLifecycleTarget: TypeAlias = Literal["started", "terminal"]
"""Claimed workflow lifecycle note kind mapped to its durable-side effect.

``workflow_started`` advances the handle to ``running`` and fires the
resume-case visualizer fallback; ``workflow_completed`` / ``workflow_failed`` / ``workflow_aborted``
advance to their terminal states and free the visualizer launch guard.
"""

_WORKFLOW_KIND_TO_STATE: dict[str, WorkflowState] = {
    "workflow_started": "running",
    "workflow_completed": "completed",
    "workflow_failed": "failed",
    "workflow_aborted": "aborted",
}
"""Claimed workflow lifecycle note kind → durable handle state (spec 57.a.5)."""

_WORKFLOW_KIND_TO_TARGET: dict[str, WorkflowLifecycleTarget] = {
    "workflow_started": "started",
    "workflow_completed": "terminal",
    "workflow_failed": "terminal",
    "workflow_aborted": "terminal",
}
"""Claimed workflow lifecycle note kind → lifecycle side-effect target."""

DetachedWorkflowUiEffect: TypeAlias = Literal["launch_visualizer", "reset_launch_guard"]
"""A typed UI effect the renderer knows how to execute.

``launch_visualizer`` opens the visualizer window (guarded, once per
orchestrator session id); ``reset_launch_guard`` frees that guard so a
re-run of the workflow opens a fresh window. The reset effect is emitted
only by the terminal lifecycle path — it never launches anything.
"""


class ParsedWorkflowLifecycleMessageDAO(BaseModel):
    """Validated, typed view of one claimed workflow lifecycle inbox message.

    Built only for inbox kinds in ``_WORKFLOW_KIND_TO_TARGET`` with a
    path-safe non-empty ``workflow_id``; every other inbox message parses to
    ``None`` and is a no-op for the workflow receive path.
    """

    model_config = ConfigDict(frozen=True)

    workflow_id: str = Field(description="Workflow identifier from the inbox payload.")
    orchestrator_session_id: str = Field(
        default="",
        description="Detached orchestrator session id, or ``" "`` when absent.",
    )
    target_state: WorkflowState = Field(
        description="Durable handle state the lifecycle note maps to.",
    )
    target: WorkflowLifecycleTarget = Field(
        description="Lifecycle side-effect target: ``started`` or ``terminal``.",
    )


class ParsedFleetUpdateDAO(BaseModel):
    """Validated compact fleet snapshot from one workflow inbox note."""

    model_config = ConfigDict(frozen=True)

    workflow_id: str = Field(description="Workflow the fleet belongs to.")
    entries: list[dict[str, object]] = Field(default_factory=list, description="Compact child fleet entries.")
    live_count: int = Field(default=0, description="Children recorded as running at note time.")


class ParsedLaunchResultDAO(BaseModel):
    """Validated, typed view of one ``launch_workflow`` tool-result payload."""

    model_config = ConfigDict(frozen=True)

    workflow_id: str = Field(
        default="",
        description="Workflow identifier, or ``" "`` when the result omits it.",
    )
    orchestrator_session_id: str = Field(
        description="Detached orchestrator session id to visualise.",
    )
    state: WorkflowState = Field(
        default="launching",
        description="State to seed in the live-state cache; defaults to ``launching``.",
    )


class LiveWorkflowLabelDAO(BaseModel):
    """One live (``launching``/``running``) workflow label for exit hints."""

    model_config = ConfigDict(frozen=True)

    workflow_id: str = Field(description="Workflow identifier.")
    state: WorkflowState = Field(description="Current cached workflow state.")


class DetachedWorkflowUiEffectDAO(BaseModel):
    """One typed UI effect emitted by the app service for the renderer.

    ``state`` carries the typed durable lifecycle state that motivated the
    effect — the renderer (not the app) decides how to interpret it, so a
    terminal ``reset_launch_guard`` effect flows end-to-end without the app
    ever branching on raw payload fields.
    """

    model_config = ConfigDict(frozen=True)

    effect: DetachedWorkflowUiEffect = Field(description="Effect kind to execute.")
    orchestrator_session_id: str = Field(
        description="Detached orchestrator session id the effect targets.",
    )
    state: WorkflowState = Field(
        default="launching",
        description="Typed durable lifecycle state the effect carries.",
    )


class HandleAdvanceOutcomeDAO(BaseModel):
    """Result of translating one claimed inbox message into durable/UI effects.

    ``effects`` is non-empty only for the started/terminal paths the
    renderer acts on; the durable handle advance and the state-cache update
    are expressed through ``advanced_handle`` / ``advanced_state`` so the
    app (and tests) can assert exactly which side of the translation fired.
    """

    model_config = ConfigDict(frozen=True)

    effects: List[DetachedWorkflowUiEffectDAO] = Field(
        default_factory=list,
        description="Typed UI effects for the renderer to execute.",
    )
    advanced_handle: bool = Field(
        default=False,
        description="True when the durable handle was successfully advanced.",
    )
    advanced_state: Optional[WorkflowState] = Field(
        default=None,
        description="Newly cached workflow state when the advance succeeded.",
    )
    workflow_id: Optional[str] = Field(
        default=None,
        description="Workflow identifier the outcome concerns, when known.",
    )


_UNSAFE_WORKFLOW_ID_MARKERS: tuple[str, ...] = ("/", "\\", "..", "\x00")
"""Path-meta sequences rejected in workflow ids (mirrors the handle store).

Inbox payloads are untrusted cross-process data; an id that could escape
the per-session ``workflows/`` directory is treated as "no lifecycle
payload" and no-ops exactly like a non-workflow message.
"""


def workflow_lifecycle_target_for_kind(*, kind: str) -> Optional[WorkflowLifecycleTarget]:
    """Return the lifecycle side-effect target for an inbox message kind.

    Args:
        kind (str): Inbox message kind (``workflow_started`` etc.).

    Returns:
        Optional[WorkflowLifecycleTarget]: ``started``/``terminal`` for
            workflow lifecycle kinds, ``None`` for every other kind.
    """
    return _WORKFLOW_KIND_TO_TARGET.get(kind)


def parse_workflow_lifecycle_message(
    *,
    kind: str,
    payload: Optional[dict[str, object]],
) -> Optional[ParsedWorkflowLifecycleMessageDAO]:
    """Parse and validate one claimed inbox message into a lifecycle payload.

    WHAT: the single validation seam for inbox-originated workflow lifecycle
        data. Non-workflow kinds, empty/unsafe workflow ids, and unknown
        kinds all parse to ``None`` — the caller treats them as no-ops.
    WHO: ``DetachedWorkflowAppService.advance_from_inbox_message``.
    WHEN: on every claimed inbox message, before any durable or UI effect.

    Args:
        kind (str): Inbox message kind.
        payload (Optional[dict[str, object]]): Raw opaque inbox payload.

    Returns:
        Optional[ParsedWorkflowLifecycleMessageDAO]: Typed lifecycle payload,
            or ``None`` when the message is not an actionable workflow
            lifecycle note.
    """
    target_state: Optional[WorkflowState] = _WORKFLOW_KIND_TO_STATE.get(kind)
    if target_state is None:
        return None
    raw_payload: dict[str, object] = payload or {}
    workflow_id: str = str(raw_payload.get("workflow_id", ""))
    if not _is_path_safe_workflow_id(workflow_id=workflow_id):
        return None
    return ParsedWorkflowLifecycleMessageDAO(
        workflow_id=workflow_id,
        orchestrator_session_id=str(raw_payload.get("orchestrator_session_id", "")),
        target_state=target_state,
        target=_WORKFLOW_KIND_TO_TARGET[kind],
    )


def parse_fleet_update_message(
    *,
    kind: str,
    payload: Optional[dict[str, object]],
) -> Optional[ParsedFleetUpdateDAO]:
    """Parse one fleet-update note, or return ``None`` for invalid inbox data.

    WHAT: Validates the independent compact snapshot carried by a fleet note.
    WHO: Called by DetachedWorkflowAppService before lifecycle processing.
    WHEN: For every claimed inbox message on the TUI receive path.

    Args:
        kind (str): Raw inbox message kind.
        payload (Optional[dict[str, object]]): Raw opaque inbox payload.

    Returns:
        Optional[ParsedFleetUpdateDAO]: Validated fleet update, or None.
    """
    if kind != "workflow_fleet_update":
        return None
    raw_payload: dict[str, object] = payload or {}
    workflow_id: str = str(raw_payload.get("workflow_id", ""))
    if not _is_path_safe_workflow_id(workflow_id=workflow_id):
        return None
    entries: object = raw_payload.get("entries", [])
    if not isinstance(entries, list):
        return None
    if not all(isinstance(entry, dict) for entry in entries):
        return None
    live_count: object = raw_payload.get("live_count", 0)
    if not isinstance(live_count, int):
        return None
    return ParsedFleetUpdateDAO(workflow_id=workflow_id, entries=entries, live_count=live_count)


def parse_launch_workflow_result(*, result_text: str) -> Optional[ParsedLaunchResultDAO]:
    """Parse and validate one ``launch_workflow`` tool-result text.

    WHAT: the single parsing seam for the launch turn's tool-result JSON.
        Malformed JSON, non-dict payloads, error JSON, and payloads without
        an orchestrator session id all parse to ``None`` — safe, no launch.
    WHO: ``DetachedWorkflowAppService.advance_from_launch_result``.
    WHEN: when a ``launch_workflow`` ``tool_result`` event streams through
        the live render path.

    Args:
        result_text (str): Raw ``launch_workflow`` tool-result text.

    Returns:
        Optional[ParsedLaunchResultDAO]: Typed launch result, or ``None``
            when the result carries no actionable orchestrator session id.
    """
    parsed: Optional[dict[str, object]] = _loads_dict_or_none(result_text=result_text)
    if parsed is None:
        return None
    orchestrator_session_id: str = str(parsed.get("orchestrator_session_id") or "")
    if not orchestrator_session_id:
        return None
    workflow_id: str = str(parsed.get("workflow_id") or "")
    state: WorkflowState = _coerce_workflow_state(value=parsed.get("state"))
    return ParsedLaunchResultDAO(
        workflow_id=workflow_id,
        orchestrator_session_id=orchestrator_session_id,
        state=state,
    )


def _loads_dict_or_none(*, result_text: str) -> Optional[dict[str, object]]:
    """Decode ``result_text`` into a JSON object or return ``None``.

    Args:
        result_text (str): Raw tool-result text.

    Returns:
        Optional[dict[str, object]]: Decoded JSON object, or ``None`` for
            malformed JSON or a non-object payload.
    """
    try:
        decoded: object = json.loads(result_text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(decoded, dict):
        return None
    return cast(dict[str, object], decoded)


def _coerce_workflow_state(*, value: object) -> WorkflowState:
    """Coerce an untrusted JSON ``state`` field to a valid ``WorkflowState``.

    Args:
        value (object): Raw JSON value for the handle ``state`` field.

    Returns:
        WorkflowState: The value when it is a valid workflow state, else
            ``launching``.
    """
    candidate: str = str(value or "launching")
    if candidate in get_args(WorkflowState):
        return cast(WorkflowState, candidate)
    return "launching"


def _is_path_safe_workflow_id(*, workflow_id: str) -> bool:
    """Return whether a workflow id is safe to use as a file name.

    Args:
        workflow_id (str): Candidate workflow id from an inbox payload.

    Returns:
        bool: ``True`` when the id is non-empty and free of path metas.
    """
    if not workflow_id:
        return False
    return not any(marker in workflow_id for marker in _UNSAFE_WORKFLOW_ID_MARKERS)


WorkflowSessionRole: TypeAlias = Literal["orchestrator", "child", "sidebar"]
"""Row role in the session list; the parent row is always ``orchestrator`` and a sidebar row ``sidebar``."""

WorkflowSessionSource: TypeAlias = Literal["workflow", "sidebar"]
"""Where a session key comes from: a workflow group or a sidebar discussion (118.a.2)."""

WorkflowSessionAvailability: TypeAlias = Literal["available", "stale", "unavailable"]
"""Whether a row reflects a fresh read, retained last-good data, or no readable data."""


class WorkflowSessionKeyDAO(BaseModel):
    """Owner-scoped composite identity of one row in the workflow session list.

    Feature 94 a.2. Transient; never persisted. The parent row's ``session_id``
    equals its ``orchestrator_session_id``. Filesystem callers still apply the
    session-id validation and containment checks; non-empty strings alone are
    not path authority.

    Attributes:
        orchestrator_session_id (str): Parent orchestrator owning the group.
        session_id (str): Exact row session; never a clipped display string.
        source (WorkflowSessionSource): ``workflow`` by default; ``sidebar`` names a sidebar
            discussion whose ``orchestrator_session_id`` is its primary (118.a.2).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    orchestrator_session_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    attached_dispatch_id: str = Field(default="", description="Transient attached batch scope, never a path.")
    source: WorkflowSessionSource = Field(
        default="workflow", description="Whether the key names a workflow member or a sidebar discussion."
    )

    @field_validator("attached_dispatch_id")
    @classmethod
    def _validate_attached_dispatch(cls, value: str) -> str:
        """Accept an unscoped detached key or canonical attached dispatch UUID."""
        return canonical_uuid(value=value) if value else value

    @property
    def is_parent(self) -> bool:
        """Return whether this key names the orchestrator's own row."""
        return self.source == "workflow" and self.session_id == self.orchestrator_session_id

    @property
    def is_sidebar(self) -> bool:
        """Return whether this key names a sidebar discussion."""
        return self.source == "sidebar"


ENDED_ORCHESTRATOR_STATUSES: frozenset[str] = frozenset({"completed", "failed", "aborted", "stalled"})
"""Orchestrator display statuses that end a workflow; every other status, unknown ones included, is live."""

RETAINED_BATCH_TAG: str = "[retained batch]"
"""Label marker of a row from an older attached batch that a newer batch replaced."""

ERROR_OUTPUT_TAG: str = "[error output]"
"""Label marker of a failed row whose agent wrote error output."""


class SubAgentCountsDAO(BaseModel):
    """Agent totals painted on a workflow's summary line (spec 123) and in the visualizer's header.

    Display only; never persisted and never membership or abort authority. A
    failed or aborted sub-agent stays visible until dismissed: in the list view
    its own row stays, and in the summary view it is counted in ``failed`` on its
    workflow's line.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    running: int = Field(default=0, ge=0, description="Sub-agents with status running.")
    queued: int = Field(default=0, ge=0, description="Sub-agents with status pending.")
    done: int = Field(default=0, ge=0, description="Sub-agents with status completed.")
    failed: int = Field(default=0, ge=0, description="Sub-agents with status failed or aborted.")

    @classmethod
    def from_statuses(cls, *, statuses: Iterable[str]) -> SubAgentCountsDAO:
        """Count display statuses.

        WHO: ``WorkflowListProjector`` for a summary line and the visualizer for its header.

        Args:
            statuses (Iterable[str]): Display status of each agent to count.

        Returns:
            SubAgentCountsDAO: Totals, with failed and aborted counted together. A status
                without a total, such as ``stalled``, is not counted.
        """
        status_counts: Counter[str] = Counter(statuses)
        return cls(
            running=status_counts["running"],
            queued=status_counts["pending"],
            done=status_counts["completed"],
            failed=status_counts["failed"] + status_counts["aborted"],
        )

    def as_text(self, *, running_label: Optional[str] = None, empty_text: str = "no sub-agents") -> str:
        """Return the counts, omitting zero counts.

        WHO: ``WorkflowSessionRowDAO.summary_label`` when a row paints its summary line, and
            the visualizer's header, which counts the orchestrator too and so names no noun.

        Args:
            running_label (Optional[str], optional): Words after the running count.
                Defaults to None, which means ``sub-agent running`` or ``sub-agents running``.
            empty_text (str, optional): Text when every count is zero. Defaults to
                ``"no sub-agents"``.

        Returns:
            str: For example ``6 sub-agents running · 2 queued``, or ``empty_text``.
        """
        running_noun: str = "sub-agent" if self.running == 1 else "sub-agents"
        labels_with_counts: tuple[tuple[int, str], ...] = (
            (self.running, f"{running_noun} running" if running_label is None else running_label),
            (self.queued, "queued"),
            (self.done, "done"),
            (self.failed, "failed"),
        )
        return " · ".join(f"{count} {label}" for count, label in labels_with_counts if count) or empty_text


class WorkflowSessionRowDAO(BaseModel):
    """Frozen presentation record for one session-list row (feature 94 a.2).

    Not persisted and not a replacement for ``SubAgentStatusDAO``; a display row
    is never cancellation authority.

    Attributes:
        key (WorkflowSessionKeyDAO): Composite row identity.
        workflow_id (Optional[str]): Detached workflow id; None for attached rows.
        task_id (Optional[str]): Child task id; None for the parent row.
        execution_id (str): Child incarnation UUID; empty for the parent or legacy rows.
        dispatch_id (str): Registering batch UUID; empty for legacy detached rows.
        role (WorkflowSessionRole): ``orchestrator`` exactly for the parent key.
        status (str): Display status supplied by registry/fleet evidence.
        task_text (str): Full task or TaskPreview label; rendered literally.
        task_text_complete (bool): True only when ``task_text`` is the full task
            from the matching incarnation's context.
        availability (WorkflowSessionAvailability): Freshness of the row's data;
            fresh rows default to ``available`` and only stale or unavailable
            projections pass it explicitly.
        sidebar (Optional[SidebarSessionDAO]): Stored sidebar facts, only for ``sidebar`` rows.
        sub_agent_counts (Optional[SubAgentCountsDAO]): Display-only summary totals, set
            only by ``WorkflowListProjector`` on orchestrator rows in the summary view.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: WorkflowSessionKeyDAO
    workflow_id: Optional[str] = None
    task_id: Optional[str] = None
    execution_id: str = ""
    dispatch_id: str = ""
    role: WorkflowSessionRole
    status: str = Field(min_length=1)
    task_summary: str = Field(
        default="", description="Prepared literal work label; never original task text."
    )
    task_text: str
    task_text_complete: bool
    availability: WorkflowSessionAvailability = "available"
    retained_batch: bool = Field(default=False, description="Display-only obsolete attached batch.")
    sidebar: Optional[SidebarSessionDAO] = Field(
        default=None, description="Stored sidebar facts; present only on sidebar rows."
    )
    sub_agent_counts: Optional[SubAgentCountsDAO] = Field(
        default=None, description="Display-only totals; present only on summary-view orchestrator rows."
    )
    has_error_output: bool = Field(
        default=False, description="Display only; a failed agent whose error output has content."
    )

    @property
    def has_visualizer(self) -> bool:
        """Return whether the visualizer key works on this row.

        Only on a summary line of a current batch: a retained batch must never open
        the parent's current visualizer.

        Returns:
            bool: True only for a current batch's summary line.
        """
        return self.sub_agent_counts is not None and not self.retained_batch

    @property
    def summary_label(self) -> Optional[str]:
        """Return the label of this row's summary line, or None when it is not one.

        WHO: ``SubAgentFleetRow`` when it paints a summary-view orchestrator row.

        Returns:
            Optional[str]: The counts, after ``[retained batch]`` for a retained batch;
                None without ``sub_agent_counts``.
        """
        if self.sub_agent_counts is None:
            return None
        tag: str = f"{RETAINED_BATCH_TAG} " if self.retained_batch else ""
        return tag + self.sub_agent_counts.as_text()

    @field_validator("execution_id", "dispatch_id")
    @classmethod
    def _validate_optional_uuid(cls, value: str) -> str:
        """Accept an empty legacy identity or a canonical UUID."""
        if value == "":
            return value
        return canonical_uuid(value=value)

    @model_validator(mode="after")
    def _validate_role_matches_key(self) -> "WorkflowSessionRowDAO":
        """Tie the parent role to the parent key and forbid a parent incarnation.

        Returns:
            WorkflowSessionRowDAO: Self after validation.

        Raises:
            ValueError: If role and key disagree, or a parent row names an execution.
        """
        if (self.role == "sidebar") != self.key.is_sidebar:
            raise ValueError("sidebar role requires a sidebar key")
        if self.role != "sidebar" and self.sidebar is not None:
            raise ValueError("only a sidebar row carries sidebar facts")
        if self.role != "sidebar" and (self.role == "orchestrator") != self.key.is_parent:
            raise ValueError("orchestrator role requires the parent key")
        if self.role == "orchestrator" and self.execution_id:
            raise ValueError("parent row has no execution identity")
        return self


class WorkflowSessionSnapshotDAO(BaseModel):
    """One immutable session-list result per refresh (feature 94 a.2).

    Attributes:
        rows (tuple[WorkflowSessionRowDAO, ...]): Rows in stable group order;
            empty hides the panel. Duplicate keys are the panel's defense, not
            rejected here.
        notice (Optional[str]): Fixed safe notice (stale/unavailable), or None.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    rows: tuple[WorkflowSessionRowDAO, ...] = ()
    notice: Optional[str] = None


class WorkflowListGroupKeyDAO(BaseModel):
    """Identify a display group, never execution authority."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["attached", "detached"] = Field(description="Membership source.")
    group_id: str = Field(min_length=1, description="Dispatch UUID or workflow ID.")

    @model_validator(mode="after")
    def _validate_identity(self) -> "WorkflowListGroupKeyDAO":
        """Validate source-qualified identity before retention."""
        if self.kind == "attached":
            canonical_uuid(value=self.group_id)
        else:
            safe_identifier(value=self.group_id)
        return self


class WorkflowListGroupDAO(BaseModel):
    """Retain observed display rows for one mounted owner only."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    key: WorkflowListGroupKeyDAO = Field(description="Source-qualified group identity.")
    orchestrator_session_id: Optional[str] = Field(
        default=None, description="Known parent, absent before observation."
    )
    rows: tuple[WorkflowSessionRowDAO, ...] = Field(default=(), description="Parent-first observed rows.")
    restored: bool = Field(default=False, description="Explicitly restored for this owner lifetime.")
    started_at: Optional[datetime] = Field(default=None, description="Detached ordering timestamp.")
    first_seen: int = Field(ge=0, description="Service-local ordering index.")
    hidden: bool = Field(default=False, description="Local display suppression.")
    retained_only: bool = Field(default=False, description="Absent from current readable membership.")

    @property
    def is_dismissible(self) -> bool:
        """Return whether the user may hide this group from the list.

        WHO: ``DetachedWorkflowAppService.apply_list_visibility`` for ``/workflows tui dismiss``.

        Returns:
            bool: True for a retained batch, and once the orchestrator has ended, even
                with a sub-agent still recorded as running. False while the
                orchestrator is live or has not been observed yet.
        """
        if self.retained_only or any(row.retained_batch for row in self.rows):
            return True
        return bool(self.rows) and self.rows[0].status in ENDED_ORCHESTRATOR_STATUSES

    @model_validator(mode="after")
    def _validate_structure(self) -> "WorkflowListGroupDAO":
        """Require parent-first rows from one source-qualified group.

        Returns:
            WorkflowListGroupDAO: Validated retained record.
        Raises:
            ValueError: Pending identity, parent or row scope is inconsistent.
        """
        if self.orchestrator_session_id is None:
            if self.key.kind != "detached" or self.rows or self.started_at is not None:
                raise ValueError("only pending detached groups may omit their parent")
            return self
        safe_identifier(value=self.orchestrator_session_id)
        if not self.rows:
            return self
        if not self.rows[0].key.is_parent:
            raise ValueError("group rows must start with their parent")
        for row in self.rows:
            if row.key.orchestrator_session_id != self.orchestrator_session_id:
                raise ValueError("group rows must share their parent")
            if self.key.kind == "attached":
                if row.key.attached_dispatch_id != self.key.group_id or row.workflow_id is not None:
                    raise ValueError("attached row must share group dispatch without a detached workflow")
            elif row.key.attached_dispatch_id or row.workflow_id != self.key.group_id:
                raise ValueError("detached row must share group workflow")
        return self


class WorkflowListVisibilityRequestDAO(BaseModel):
    """Request local visibility, never a lifecycle mutation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    action: Literal["dismiss", "show"] = Field(description="Display operation.")
    target_id: Optional[str] = Field(default=None, description="Exact dismiss alias, or all groups.")

    @field_validator("target_id")
    @classmethod
    def _validate_target(cls, value: Optional[str]) -> Optional[str]:
        """Accept only a safe exact alias."""
        return None if value is None else safe_identifier(value=value)

    @model_validator(mode="after")
    def _validate_action(self) -> "WorkflowListVisibilityRequestDAO":
        """Show always restores all hidden groups."""
        if self.action == "show" and self.target_id is not None:
            raise ValueError("show accepts no target")
        return self


class WorkflowListVisibilityOutcomeDAO(BaseModel):
    """Carry committed projection and fixed feedback to the app."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    action: Literal["dismiss", "show"] = Field(description="Requested operation.")
    outcome: Literal["changed", "unchanged", "unknown", "ambiguous", "unavailable", "running"] = Field(
        description="Closed result; running means that only live groups matched a dismiss and all stay listed."
    )
    changed_groups: int = Field(default=0, ge=0, description="Changed flags, not rows.")
    target_id: Optional[str] = Field(default=None, description="Validated alias.")
    snapshot: WorkflowSessionSnapshotDAO = Field(description="Immediate visible projection.")

    @field_validator("target_id")
    @classmethod
    def _validate_target(cls, value: Optional[str]) -> Optional[str]:
        """Keep feedback aliases within the shared safe-identifier contract."""
        return None if value is None else safe_identifier(value=value)

    @model_validator(mode="after")
    def _validate_outcome(self) -> "WorkflowListVisibilityOutcomeDAO":
        """Require truthful changed counts and explicit refusal targets."""
        if (self.outcome == "changed") != (self.changed_groups > 0):
            raise ValueError("only changed outcomes have positive changed_groups")
        if self.outcome in {"unknown", "ambiguous"} and self.target_id is None:
            raise ValueError("unknown and ambiguous outcomes require a target")
        if self.outcome == "running" and self.action != "dismiss":
            raise ValueError("only a dismiss is refused for running groups")
        return self

    @property
    def rendered(self) -> str:
        """Return visibility-only feedback after the projection is painted."""
        if self.outcome == "unavailable":
            return "Workflow list unavailable in this session."
        if self.outcome == "unknown":
            return f"No workflow {self.target_id} in this session list."
        if self.outcome == "ambiguous":
            return f"Workflow {self.target_id} is ambiguous; use its workflow ID."
        if self.outcome == "running":
            return self._running_line()
        if self.outcome == "changed":
            return self._changed_line()
        if self.action == "show":
            return "No hidden workflow groups to show."
        if self.target_id is not None:
            return f"Workflow {self.target_id} is already hidden."
        return "No visible workflow groups to hide."

    def _running_line(self) -> str:
        """Say that running workflows were kept in the list."""
        if self.target_id is not None:
            return f"Workflow {self.target_id} is still running and stays listed."
        return "No ended workflow groups to hide. Running workflows stay listed."

    def _changed_line(self) -> str:
        """Describe changed groups without claiming execution changed."""
        if self.action == "show":
            return f"Shown {self.changed_groups} previously hidden workflow group(s). Retained rows may be stale."
        return (
            f"Hidden {self.changed_groups} workflow group(s). Execution continues. "
            "Use /workflows tui show to restore."
        )


SessionProgressAvailability: TypeAlias = Literal["available", "empty", "stale", "unavailable"]
"""Readability of one progress observation; ``stale`` keeps the last-good paint."""


class ChildAbortTargetDAO(BaseModel):
    """Immutable child identity captured when abort confirmation opens (feature 94 a.4).

    Never replaced with a refreshed row's identity after confirmation; read-only
    observation consumers never build one.

    Attributes:
        key (WorkflowSessionKeyDAO): Child row key; never the parent key.
        run_id (str): Runner invocation that must still own the child.
        execution_id (str): Exact target incarnation.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: WorkflowSessionKeyDAO
    run_id: str
    execution_id: str

    @field_validator("run_id", "execution_id")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        """Require canonical run and execution UUIDs."""
        return canonical_uuid(value=value)

    @field_validator("key")
    @classmethod
    def _validate_child_key(cls, value: WorkflowSessionKeyDAO) -> WorkflowSessionKeyDAO:
        """Refuse the orchestrator's own key and any sidebar key; only children can be aborted."""
        if value.is_parent or value.is_sidebar:
            raise ValueError("abort target must name a child session")
        return value


class SessionProgressHeaderDAO(BaseModel):
    """Who a progress view shows: verified model, launching session and task label (118.a.1).

    A read-only projection of records that already exist. It grants no control. Direct
    construction is strict; ``from_evidence`` is the tolerant door the loader uses, so
    one unusable value never hides another.

    Attributes:
        model_name (Optional[str]): Verified model; None when unknown.
        parent_session_id (Optional[str]): Canonical UUID of the launching session.
        task_summary (str): Concise Subagent Task, separate from the task details.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_name: Optional[str] = Field(default=None, description="Verified model; None when unknown.")
    parent_session_id: Optional[str] = Field(
        default=None, description="Canonical UUID of the launching session."
    )
    task_summary: str = Field(default="", description="Concise Subagent Task, separate from details.")

    @field_validator("model_name")
    @classmethod
    def _validate_model_name(cls, value: Optional[str]) -> Optional[str]:
        """Accept only a non-empty, printable, already stripped model name."""
        if value is None:
            return None
        if not value or value != value.strip() or not value.isprintable():
            raise ValueError("model name must be non-empty, printable and stripped")
        return value

    @field_validator("parent_session_id")
    @classmethod
    def _validate_parent_session_id(cls, value: Optional[str]) -> Optional[str]:
        """Accept only a canonical UUID parent."""
        return None if value is None else canonical_uuid(value=value)

    @classmethod
    def from_evidence(
        cls,
        *,
        own_session_id: str,
        model_name: Optional[str],
        parent_session_id: Optional[str],
        task_summary: str = "",
    ) -> "SessionProgressHeaderDAO":
        """Build a header from untrusted evidence, dropping each unusable part independently.

        Args:
            own_session_id (str): The session the header describes; it is never its own parent.
            model_name (Optional[str]): Candidate model; unusable text becomes None.
            parent_session_id (Optional[str]): Candidate parent; a non-UUID or the
                session itself becomes None.
            task_summary (str, optional): Task label. Defaults to "".

        Returns:
            SessionProgressHeaderDAO: Header carrying only the usable evidence.
        """
        parent: Optional[str] = cls._usable(
            candidate={"parent_session_id": parent_session_id}
        ).parent_session_id
        return cls(
            model_name=cls._usable(candidate={"model_name": model_name}).model_name,
            parent_session_id=None if parent == own_session_id else parent,
            task_summary=task_summary,
        )

    @classmethod
    def _usable(cls, *, candidate: dict[str, Optional[str]]) -> "SessionProgressHeaderDAO":
        """Validate one candidate field alone; an unusable value yields the empty header."""
        try:
            return cls.model_validate(candidate)
        except ValidationError:
            return cls()


SidebarPhase: TypeAlias = Literal["preparing", "ready", "answering", "stopping", "ending", "failed"]
"""Where a live sidebar is in its life; the modal's keys act on this and nothing older."""


class SessionProgressSnapshotDAO(BaseModel):
    """Bounded public progress for one selected session (feature 94 a.3).

    Transient result of ``WorkflowVisualizerLoader.load_session_progress``; never
    persisted and never a raw payload bag. ``source_generation`` names the source
    kind, execution and file identity and stays fixed across appends, while
    ``revision`` changes whenever the bounded content changes.

    Attributes:
        key (WorkflowSessionKeyDAO): Observed session.
        execution_id (str): Child incarnation UUID; empty for parent or legacy rows.
        dispatch_id (str): Batch or run identity UUID; empty when unknown.
        entries (tuple[TranscriptEntryDAO, ...]): At most 2,000 public entries.
        revision (str): Content revision; empty when nothing was read.
        source_generation (str): Source identity independent of appends.
        availability (SessionProgressAvailability): Readability of this observation.
        observed_at (str): UTC ISO-8601 observation time.
        notice (Optional[str]): Fixed safe notice, never adapter error text.
        task_text (str): Full task or preview, rendered literally.
        task_text_complete (bool): True only for the matching incarnation's full task.
        status (str): Display execution status.
        membership_removed (bool): True only for authoritative removal; no content.
        final_read_complete (bool): True only after a stable terminal source read.
        abort_target (Optional[ChildAbortTargetDAO]): Confirmation identity; None in
            read-only consumers.
        header (SessionProgressHeaderDAO): Verified model, parent and task label;
            the empty default when evidence is unknown or the snapshot reports removal.
        sidebar (Optional[SidebarSessionDAO]): Stored sidebar facts for a sidebar view.
        sidebar_phase (Optional[SidebarPhase]): Live sidebar phase; ``None`` for other views.
        sidebar_waiting_messages (int): Messages the live sidebar's agent has not taken yet.
        sidebar_send_action (Literal["none", "send", "retry"]): Send-to-parent affordance (118.a.3).
        sidebar_send_turn_id (Optional[str]): Sidebar turn the send action is bound to.
        sidebar_send_hint (Optional[str]): Fixed hint shown when the session has no live channel.
        sidebar_serial (int): Order of the live sidebar's status changes; a view ignores an older one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: WorkflowSessionKeyDAO
    execution_id: str = ""
    dispatch_id: str = ""
    entries: tuple[TranscriptEntryDAO, ...] = ()
    revision: str
    source_generation: str
    availability: SessionProgressAvailability
    observed_at: str
    notice: Optional[str] = None
    task_text: str
    task_text_complete: bool
    status: str
    membership_removed: bool = False
    final_read_complete: bool = False
    abort_target: Optional[ChildAbortTargetDAO] = None
    header: SessionProgressHeaderDAO = Field(
        default_factory=SessionProgressHeaderDAO, description="Verified model, parent and task label."
    )
    sidebar: Optional[SidebarSessionDAO] = Field(
        default=None, description="Stored sidebar facts when the key names a sidebar discussion."
    )
    sidebar_phase: Optional[SidebarPhase] = Field(
        default=None, description="Live sidebar phase; None for other views."
    )
    sidebar_waiting_messages: int = Field(
        default=0, ge=0, description="Messages typed into the running turn that the agent has not taken yet."
    )
    sidebar_send_action: Literal["none", "send", "retry"] = Field(
        default="none", description="Send-to-parent affordance; 118.a.3 gives it meaning."
    )
    sidebar_send_turn_id: Optional[str] = Field(
        default=None, description="Canonical sidebar turn ID the send action is bound to."
    )
    sidebar_send_hint: Optional[Literal["Send unavailable: no live channel for this session"]] = Field(
        default=None, description="Fixed hint shown when the session has no live channel."
    )
    sidebar_serial: int = Field(
        default=0,
        ge=0,
        description="Order of the live sidebar's status changes; 0 for a stored sidebar. A view ignores an older one.",
    )

    @field_validator("execution_id", "dispatch_id")
    @classmethod
    def _validate_optional_uuid(cls, value: str) -> str:
        """Accept an empty legacy identity or a canonical UUID."""
        return value if value == "" else canonical_uuid(value=value)

    @model_validator(mode="after")
    def _validate_consistency(self) -> "SessionProgressSnapshotDAO":
        """Reject authority, removal or completion claims the content cannot support.

        Returns:
            SessionProgressSnapshotDAO: Self after validation.

        Raises:
            ValueError: If the parent names an execution, the abort target names a
                different session or incarnation, a removal carries content, completion
                or a header, the header's parent is the session itself, or a final read
                is not readable.
        """
        if self.key.is_parent and self.execution_id:
            raise ValueError("parent progress has no execution identity")
        target = self.abort_target
        if target is not None and (target.key, target.execution_id) != (self.key, self.execution_id):
            raise ValueError("abort target must match the observed session and execution")
        if self.membership_removed and (self.entries or self.final_read_complete or target is not None):
            raise ValueError("removed membership carries no content, completion or authority")
        if self.final_read_complete and self.availability not in {"available", "empty"}:
            raise ValueError("final read requires a readable source")
        if self.membership_removed and self.header != SessionProgressHeaderDAO():
            raise ValueError("removed membership carries the default header")
        if self.header.parent_session_id == self.key.session_id:
            raise ValueError("a session cannot be its own parent")
        if not self.key.is_sidebar and (
            self.sidebar is not None
            or self.sidebar_phase is not None
            or self.sidebar_waiting_messages != 0
            or self.sidebar_send_action != "none"
            or self.sidebar_send_turn_id is not None
            or self.sidebar_send_hint is not None
            or self.sidebar_serial != 0
        ):
            raise ValueError("sidebar facts require a sidebar key")
        if (self.sidebar_send_action != "none") != (self.sidebar_send_turn_id is not None):
            raise ValueError("a send action and its turn ID go together")
        return self

    @property
    def is_readable(self) -> bool:
        """Return whether the entries are current content: availability 'available' or 'empty'."""
        return self.availability in {"available", "empty"}


SidebarMode: TypeAlias = Literal["live", "history"]
"""How the shared progress modal shows a sidebar: a live discussion or a read-only reread."""


class SidebarViewDAO(BaseModel):
    """What the shared progress modal needs to open a sidebar view at once (118.a.2 §2).

    Attributes:
        mode (SidebarMode): ``live`` for the open discussion, ``history`` for a read-only reread.
        sidebar_subject (str): The subject painted in the header before any read completes.
        history_reader (Optional[HistoryReader]): Reads the stored entries the transcript shows first.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    mode: SidebarMode = Field(description="Live discussion or read-only history view.")
    sidebar_subject: str = Field(min_length=1, description="Subject shown in the header immediately.")
    history_reader: Optional[Callable[[], Awaitable[list[TranscriptEntryDAO]]]] = Field(
        default=None, description="Reads the stored transcript entries shown before any live event."
    )


class ProgressViewportDAO(BaseModel):
    """Retain a reader's offsets independently of execution and persistence (feature 94 a.3).

    In-memory only: the app's progress sink keeps one per recently visited
    session key (bounded LRU) and never writes it to history. The key lives in
    that cache, not in this value.

    Attributes:
        x (float): Horizontal scroll offset in cells.
        y (float): Vertical scroll offset in lines.
        following (bool): Whether the reader was at the tail, so new output should
            keep the view at the end; a new view starts following.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    x: float = 0.0
    y: float = 0.0
    following: bool = True

    @classmethod
    def capture(cls, *, log: "RichLog") -> "ProgressViewportDAO":
        """Capture the visible position immediately before a screen update.

        WHAT: Records both offsets and treats a log at (or beyond) its maximum
            vertical offset as following; an empty log is therefore following.
        WHO: SessionProgressScreen at delivery time and on minimize.
        WHEN: Just before the screen changes the log's content, never when the
            background read starts, because the reader may scroll meanwhile.

        Args:
            log (RichLog): Mounted progress log owned by the screen.

        Returns:
            ProgressViewportDAO: Bottom-follow intent and exact current offsets.
        """
        return cls(x=log.scroll_x, y=log.scroll_y, following=log.scroll_y >= log.max_scroll_y)

    def restore(self, *, log: "RichLog") -> bool:
        """Move the log back to this position after its content and layout changed.

        WHAT: A following viewport jumps to the new end and keeps the current
            horizontal offset; otherwise both saved offsets are clamped to the
            current scrollable range. Before the log's first resize, writes
            queue as deferred renders: strips exist in ``lines`` but are blank,
            so the scrollable range is provisional and clamping to it would
            discard a saved pan; the restore stays pending for the layout that
            renders the deferred writes into measurable lines.
        WHO: SessionProgressScreen, only while its paint and user-navigation
            revisions still match the delivery that captured this value.
        WHEN: After the layout that follows a paint.

        Args:
            log (RichLog): Same mounted log after content/layout update.

        Returns:
            bool: True when the saved position was reached; False when the
                current range clamped it (for example, wide lines not laid out yet).
        """
        if self.following:
            # x_axis=False keeps a horizontal pan while following the tail.
            log.scroll_end(animate=False, immediate=True, x_axis=False)
            return True
        if not log._size_known or log._deferred_renders:
            # The log's first layout has not run or renders are still deferred;
            # written content is provisional and the scrollable range is not
            # final, so landing now would lose the saved position.
            return False
        if self.x > 0 and log.max_scroll_x > 0 and not log.allow_horizontal_scroll:
            # A horizontal pan lands only once the horizontal scrollbar is
            # permitted; while it is not yet shown, scroll_to silently drops
            # x (allow_horizontal_scroll is False), so stay pending for the
            # layout that shows it. A settled zero horizontal range is a
            # valid layout, not a race: x clamps to zero below while the
            # reachable vertical offset still restores.
            return False
        log.scroll_to(
            x=min(self.x, log.max_scroll_x),
            y=min(self.y, log.max_scroll_y),
            animate=False,
            immediate=True,
        )
        # Measured content can be scrollable before Textual enables its scrollbar.
        # In that interval scroll_to ignores the axis despite an in-range target.
        return log.scroll_x == self.x and log.scroll_y == self.y
