"""Pydantic DAOs for ``SloAgentSession`` — sessions/dao.py.

Canonical location for ``SessionConfigDAO`` and the
``AgentEventSubscriber`` type alias. Moved from the top-level
``session_dao.py`` as part of the sessions/ submodule (spec 04).
"""

from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import Awaitable, Callable, Literal, Optional

from langchain_core.tools import BaseTool
from pydantic import BaseModel, ConfigDict, Field, ModelWrapValidatorHandler, ValidationError, model_validator

from src.agents.hooks import Hook, ShouldStopAfterTurnHook
from src.agents.providers.model_pool import ModelPoolDAO
from src.agents.model_catalog.dao import ModelCatalogSnapshotDAO
from src.agents.slo_agent.history.dao import SessionRole, SidebarSessionDAO
from src.auth.credential_dao import AuthType
from src.channels.dao import SessionSettingsDAO
from src.agents.slo_agent.history.filesystem_store import default_history_root
from src.agents.slo_agent.compaction.context_window import ContextWindowSnapshotDAO
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.reasoning_capabilities import ReasoningLevel

__all__ = [
    "AgentEventSubscriber",
    "ContextWindowSnapshotDAO",
    "ManualCompactionResultDAO",
    "ManualCompactionStatus",
    "PreflightBypassNoticeDAO",
    "PreflightDecisionDAO",
    "SessionConfigDAO",
    "SidebarModelDAO",
    "SidebarRequestDAO",
    "SidebarRunPolicyDAO",
]


AgentEventSubscriber = Callable[[AgentStreamEventDAO], Awaitable[None]]
"""Async callable invoked once per ``AgentStreamEventDAO`` the session yields."""

ManualCompactionStatus = Literal["compacted", "nothing_to_compact", "unavailable", "failed"]
"""Terminal states of one operator-requested Manual Compaction."""


class ManualCompactionResultDAO(BaseModel):
    """Typed operator outcome for one Manual Compaction."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ManualCompactionStatus
    context_window_snapshot: Optional[ContextWindowSnapshotDAO] = None
    detail: Optional[str] = None


class PreflightBypassNoticeDAO(BaseModel):
    """Describe a local token-window state that waiting cannot resolve."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: Literal["empty_token_window_oversized_request"]
    estimated_tokens: int = Field(gt=0)
    tokens_per_minute: int = Field(gt=0)


class PreflightDecisionDAO(BaseModel):
    """Carry one successful local preflight result to its single consumer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    estimated_tokens: int = Field(gt=0)
    now_seconds: float = Field(ge=0.0)
    wait_seconds: int = Field(ge=0)
    bypass: PreflightBypassNoticeDAO | None = None


SIDEBAR_RAW_BODY_MAX_BYTES: int = 16_384
"""Largest raw ``/sidebar`` argument text, in UTF-8 bytes."""

SIDEBAR_EXCERPT_MAX_BYTES: int = 8_192
"""Largest quoted excerpt, in UTF-8 bytes."""

SIDEBAR_USAGE: str = "Usage: /sidebar <subject> (optional Markdown quote)."
"""The one refusal line shown for every unparsable ``/sidebar`` draft."""


class SidebarRequestDAO(BaseModel):
    """What the operator asked a sidebar to discuss: a subject and an optional quoted excerpt (118.a.2 §3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sidebar_subject: str = Field(description="Nonblank subject, at most 512 UTF-8 bytes.")
    excerpt: Optional[str] = Field(
        default=None, description="Quoted reference text, at most 8,192 UTF-8 bytes."
    )

    @model_validator(mode="after")
    def _validate_bounds(self) -> "SidebarRequestDAO":
        """Validate the subject through its stored shape and bound the excerpt.

        Returns:
            SidebarRequestDAO: ``self`` when valid.

        Raises:
            ValueError: When the subject is blank or oversized, or the excerpt is oversized.
        """
        SidebarSessionDAO(sidebar_subject=self.sidebar_subject, reasoning_level="off")
        if self.excerpt is not None and len(self.excerpt.encode("utf-8")) > SIDEBAR_EXCERPT_MAX_BYTES:
            raise ValueError("excerpt exceeds 8192 UTF-8 bytes")
        return self

    @classmethod
    def parse(cls, *, arguments: str) -> "SidebarRequestDAO":
        """Parse the text after ``/sidebar`` into a request.

        Grammar: the separator before the body is ASCII spaces or one line break (a leading tab,
        no-break space or other whitespace is refused); the raw body is at most 16,384 UTF-8 bytes; CRLF and CR become LF; control
        characters other than tab and LF are rejected; one contiguous quote block (lines that start
        with up to three spaces and ``>``) becomes the excerpt; every other line, trimmed and joined
        with single spaces, becomes the subject.

        Args:
            arguments (str): Everything after the command token and its separator.

        Returns:
            SidebarRequestDAO: The validated request.

        Raises:
            ValueError: On any grammar violation, or when the subject or excerpt is out of bounds.
        """
        if len(arguments.encode("utf-8", errors="replace")) > SIDEBAR_RAW_BODY_MAX_BYTES:
            raise ValueError("sidebar body exceeds 16384 UTF-8 bytes")
        if arguments[:1].isspace() and arguments[:1] not in " \r\n":
            raise ValueError("sidebar separator must be ASCII spaces or one line break")
        body: str = arguments.replace("\r\n", "\n").replace("\r", "\n")
        if any(unicodedata.category(character) == "Cc" and character not in "\t\n" for character in body):
            raise ValueError("sidebar body contains control characters")
        lines: list[str] = body.split("\n")
        quote_indexes: list[int] = [
            index for index, line in enumerate(lines) if cls._is_quote_line(line=line)
        ]
        excerpt: Optional[str] = cls._excerpt_from(lines=lines, quote_indexes=quote_indexes)
        quote_span: range = range(quote_indexes[0], quote_indexes[-1] + 1) if quote_indexes else range(0)
        subject: str = " ".join(
            line.strip() for index, line in enumerate(lines) if index not in quote_span and line.strip()
        )
        return cls(sidebar_subject=subject, excerpt=excerpt)

    @staticmethod
    def _is_quote_line(*, line: str) -> bool:
        """Return whether a line starts with up to three spaces and ``>``."""
        indent: int = len(line) - len(line.lstrip(" "))
        return indent <= 3 and line[indent:].startswith(">")

    @classmethod
    def _excerpt_from(cls, *, lines: list[str], quote_indexes: list[int]) -> Optional[str]:
        """Build the excerpt from the single quote block, or ``None`` when there is none.

        Args:
            lines (list[str]): The LF-normalized body lines.
            quote_indexes (list[int]): Indexes of the quote lines, ascending.

        Returns:
            Optional[str]: The unquoted block without outer blank lines, or ``None`` when empty.

        Raises:
            ValueError: When a non-blank, non-quote line sits inside the quote region.
        """
        if not quote_indexes:
            return None
        block: list[str] = []
        for line in lines[quote_indexes[0] : quote_indexes[-1] + 1]:
            if not line.strip():
                block.append("")
                continue
            if not cls._is_quote_line(line=line):
                raise ValueError("sidebar body has more than one quote block")
            unquoted: str = line.lstrip(" ")[1:]
            block.append(unquoted[1:] if unquoted.startswith(" ") else unquoted)
        while block and not block[0].strip():
            block.pop(0)
        while block and not block[-1].strip():
            block.pop()
        return "\n".join(block) or None


class SidebarModelDAO(BaseModel):
    """The primary's routed model and effective reasoning, captured once for a sidebar (118.a.2 §3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    settings: SessionSettingsDAO = Field(description="Routed model name and effective reasoning level.")
    snapshot: Optional[ModelCatalogSnapshotDAO] = Field(
        default=None, description="Catalog generation the primary used, when it had one."
    )
    auth_type: Optional[AuthType] = Field(
        default=None, description="Credential lane only; never credentials."
    )


class SidebarRunPolicyDAO(BaseModel):
    """Which optional run features a session keeps; every flag is off for a sidebar (118.a.2 §4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enable_core_tools: bool = Field(description="Whether the built-in tool bundle is passed to the agent.")
    discover_project_context: bool = Field(description="Whether project context files are discovered.")
    discover_plugins: bool = Field(description="Whether plugins are discovered and loaded.")
    enable_compaction: bool = Field(description="Whether automatic compaction may run.")
    enable_continuations: bool = Field(description="Whether continuation attempts may be derived.")
    replay_history: bool = Field(
        description="Whether prior turns are replayed to the provider; off keeps each turn to prompt plus input.",
    )


class SessionConfigDAO(BaseModel):
    """Caller-supplied config for ``SloAgentSession.build``.

    Fields:
        workdir (Path): Resolved absolute workdir the agent operates in.
        model_name (Optional[str]): Identifier forwarded to
            ``LLMFactory.create``. ``None`` falls back to
            ``cfg("DEFAULT_MODEL_NAME")`` at the call site.
        reasoning_level (Optional[ReasoningLevel]): Optional startup
            override for the seeded active reasoning level. ``None``
            uses the model's default seeded level.
        system_prompt (Optional[str]): Overrides the prompt builder when
            present. ``None`` uses the runtime ``SystemPromptBuilder``.
        should_stop_after_turn_hook (Optional[ShouldStopAfterTurnHook]):
            Custom stop hook. ``None`` falls back to
            ``Hook.should_stop_after_turn_hook`` (the never-stop default).
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    workdir: Path
    model_name: Optional[str] = None
    model_pool_dao: Optional["ModelPoolDAO"] = None
    """Optional priority-ordered model pool. When set, the session builds a
    ``ModelPool`` (multi-model fallback) instead of a single model. ``None``
    keeps the single-model path. The first entry's model name should match
    ``model_name`` so title/usage have a stable configured identity."""
    reasoning_level: Optional[ReasoningLevel] = None
    system_prompt: Optional[str] = None
    should_stop_after_turn_hook: Optional[ShouldStopAfterTurnHook] = Field(default=None)
    workspace_file: Optional[Path] = None
    """Optional VSCode ``.code-workspace`` file to load additive context from."""
    session_id: Optional[str] = None
    """Explicit session id for resume. ``None`` triggers a fresh UUID4."""
    history_root: Optional[Path] = None
    """Override root for persisted history. ``None`` resolves to
    ``~/.slo/sessions/history`` via ``default_history_root``."""
    enable_history: bool = True
    """Persistent session history is on by default (sub-spec 05.c)."""
    extra_tools: Optional[list[BaseTool]] = Field(default=None)
    """Optional additional tools merged into the agent's tool bundle at build time.

    Used to inject the ``spawn_sub_agents`` tool for orchestrator sessions.
    Any provided tools are appended after the standard extended bundle so the
    base 9-tool set is always available.
    """
    append_system_prompt: Optional[str] = None
    """Optional text appended to the base system prompt at agent build time.

    Set by ``SloAgentSession.attach_sub_agent_pool()`` to inject the
    orchestrator constraint addendum so the LLM only calls
    ``spawn_sub_agents`` on explicit user request.
    """
    fallback_notice: Optional[str] = None
    """Operator-visible notice when the requested model was invalid and a
    fallback model was selected. Rendered once by the TUI on startup.
    """
    plugin_paths: list[Path] = Field(default_factory=list)
    """Explicit trusted plugin paths supplied in repeatable CLI argument order."""
    session_role: SessionRole = "primary"
    """Who launches this session (113.a.2.12). Persisted only when its metadata is first created.

    The default ``primary`` covers the TUI, ``/new`` and the session host, which have no launcher.
    A headless run or a pool child sets it explicitly.
    """
    parent_session_id: Optional[str] = None
    """Canonical UUID of the launching session (113.a.2.12); ``None`` when there is none."""
    sidebar: Optional[SidebarSessionDAO] = Field(
        default=None,
        description="Sidebar-discussion facts persisted when this session's metadata is first created.",
    )
    """Sidebar-discussion facts persisted when this session's metadata is first created (118.a.2)."""
    sidebar_run_policy: Optional[SidebarRunPolicyDAO] = Field(
        default=None,
        description="Run-feature switches for a sidebar session; None keeps every feature on.",
    )
    """Run-feature switches for a sidebar session; ``None`` keeps every feature on."""

    @model_validator(mode="after")
    def _align_model_name_with_pool_primary(self) -> "SessionConfigDAO":
        """Force ``model_name`` to the pool's primary when a pool is configured.

        The configured identity, startup copy, and pool primary must agree (the
        ``model_pool_dao`` docstring's invariant). ``model_name`` is often
        resolved independently of the pool at the construction sites, so this
        validator makes the first pool entry authoritative whenever a pool is set.

        Returns:
            SessionConfigDAO: ``self``, with ``model_name`` aligned to the pool
                primary when ``model_pool_dao`` is present.
        """
        if self.model_pool_dao is not None and self.model_pool_dao.entries:
            self.model_name = self.model_pool_dao.entries[0].model_name
        return self

    def resolved_history_root(self) -> Path:
        """Return the configured history root or the default.

        Returns:
            Path: Resolved absolute history root directory.
        """
        return self.history_root or default_history_root()

    def history_enabled(self) -> bool:
        """Return whether persisted history is enabled for this session.

        Returns:
            bool: True when canonical on-disk history should be used.
        """
        return self.enable_history

    def resolved_stop_hook(self) -> ShouldStopAfterTurnHook:
        """Return the supplied hook, or the default if ``None``.

        Returns:
            ShouldStopAfterTurnHook: A non-``None`` hook callable.
        """
        return self.should_stop_after_turn_hook or Hook.should_stop_after_turn_hook


OperatorAttentionReason = Literal[
    "Authentication required", "Model preparation required", "Run failed; review Slo", "Approval required"
]
SessionReportingState = Literal["idle", "working", "blocked"]


class OperatorAttentionDAO(BaseModel):
    """Process-local human attention, never a history event."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    token: int = Field(ge=0, strict=True, description="Session-owned attention serial.")
    reason: OperatorAttentionReason = Field(description="Fixed human intervention reason.")


class SessionReportingStateDAO(BaseModel):
    """Observation state independent of execution authority."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    state: SessionReportingState = Field(description="Observed session activity.")
    block_reason: Optional[OperatorAttentionReason] = Field(
        default=None, description="Reason only when blocked."
    )

    @model_validator(mode="after")
    def _require_reason_pair(self) -> SessionReportingStateDAO:
        """Require a reason exactly when blocked."""
        if (self.state == "blocked") != (self.block_reason is not None):
            raise ValueError("Invalid reporting state.")
        return self


class HerdrOrchestratorProvenanceDAO(BaseModel):
    """Private process-local attachment identity; never serialize this object."""

    model_config = ConfigDict(
        frozen=True, extra="forbid", arbitrary_types_allowed=True, hide_input_in_errors=True
    )
    tools: tuple[BaseTool, ...] = Field(repr=False, description="Exact attached tool identities in order.")
    system_prompt: Optional[str] = Field(repr=False, description="Exact attached system prompt.")
    append_system_prompt: Optional[str] = Field(repr=False, description="Exact attached prompt suffix.")

    @model_validator(mode="wrap")
    @classmethod
    def _private_validation(
        cls, value: object, handler: ModelWrapValidatorHandler[HerdrOrchestratorProvenanceDAO]
    ) -> HerdrOrchestratorProvenanceDAO:
        """Discard rejected provenance inputs rather than exposing tool or prompt data."""
        try:
            return handler(value)
        except (ValidationError, ValueError, TypeError, AttributeError):
            raise ValidationError.from_exception_data(
                title="Provenance validation",
                hide_input=True,
                line_errors=[
                    {
                        "type": "value_error",
                        "loc": (),
                        "input": None,
                        "ctx": {"error": ValueError("Invalid provenance.")},
                    }
                ],
            ) from None
