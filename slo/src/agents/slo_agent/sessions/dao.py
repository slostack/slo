"""Pydantic DAOs for ``SloAgentSession`` — sessions/dao.py.

Canonical location for ``SessionConfigDAO`` and the
``AgentEventSubscriber`` type alias. Moved from the top-level
``session_dao.py`` as part of the sessions/ submodule (spec 04).
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Awaitable, Callable, Literal, Optional

from langchain_core.tools import BaseTool
from pydantic import BaseModel, ConfigDict, Field, ModelWrapValidatorHandler, ValidationError, model_validator

from src.agents.hooks import Hook, ShouldStopAfterTurnHook
from src.agents.providers.model_pool import ModelPoolDAO
from src.agents.model_catalog.dao import ModelCatalogSnapshotDAO
from src.agents.slo_agent.history.dao import SIDEBAR_SUBJECT_MAX_BYTES, SessionRole, SidebarSessionDAO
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
    "SidebarRequestError",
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

SIDEBAR_USAGE: str = "Usage: /sidebar <subject> (optional Markdown quote or code block)."
"""Notice shown when a ``/sidebar`` draft has no subject."""

_FENCE_OPENING: re.Pattern[str] = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")
"""Opening line of a Markdown code fence; group 1 is its marker."""


class SidebarRequestError(ValueError):
    """A ``/sidebar`` draft was refused; the message is the exact notice for the operator."""


class SidebarRequestDAO(BaseModel):
    """What the operator asked a sidebar to discuss: a subject and an optional quote or code excerpt (118.a.2 §3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sidebar_subject: str = Field(description="Nonblank subject, at most 512 UTF-8 bytes.")
    excerpt: Optional[str] = Field(
        default=None, description="Quoted text and code blocks, at most 8,192 UTF-8 bytes."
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
        no-break space or other whitespace is refused); the raw body is at most 16,384 UTF-8 bytes;
        CRLF and CR become LF; control characters other than tab and LF are rejected. Fenced code
        blocks (kept exactly as typed, fences included) and quote blocks (lines that start with up
        to three spaces and ``>``, unquoted) form the excerpt, in order, separated by one blank
        line. Every other line, trimmed and joined with single spaces, becomes the subject.

        Args:
            arguments (str): Everything after the command token and its separator.

        Returns:
            SidebarRequestDAO: The validated request.

        Raises:
            SidebarRequestError: On any grammar violation, or when the subject or excerpt is out
                of bounds; its text is the notice for the operator.
        """
        cls._require_within(label="Sidebar text", text=arguments, max_bytes=SIDEBAR_RAW_BODY_MAX_BYTES)
        if arguments[:1].isspace() and arguments[:1] not in " \r\n":
            raise SidebarRequestError("Put a space or a line break after /sidebar.")
        body: str = arguments.replace("\r\n", "\n").replace("\r", "\n")
        if any(unicodedata.category(character) == "Cc" and character not in "\t\n" for character in body):
            raise SidebarRequestError("Sidebar text contains control characters.")
        subject, excerpt = cls._split_body(lines=body.split("\n"))
        if not subject:
            raise SidebarRequestError(SIDEBAR_USAGE)
        cls._require_within(label="Sidebar subject", text=subject, max_bytes=SIDEBAR_SUBJECT_MAX_BYTES)
        cls._require_within(
            label="Quoted text and code", text=excerpt or "", max_bytes=SIDEBAR_EXCERPT_MAX_BYTES
        )
        return cls(sidebar_subject=subject, excerpt=excerpt)

    @staticmethod
    def _require_within(*, label: str, text: str, max_bytes: int) -> None:
        """Refuse text larger than its limit, naming both sizes.

        Args:
            label (str): What the text is, as shown to the operator.
            text (str): Text to measure.
            max_bytes (int): Largest accepted size in UTF-8 bytes.

        Raises:
            SidebarRequestError: When the text is too large.
        """
        size: int = len(text.encode("utf-8", errors="replace"))
        if size > max_bytes:
            raise SidebarRequestError(f"{label} is {size:,} bytes; the limit is {max_bytes:,}.")

    @classmethod
    def _split_body(cls, *, lines: list[str]) -> tuple[str, Optional[str]]:
        """Separate the subject lines from the fenced and quoted blocks.

        A fence is recognized before a quote, so ``>`` inside code stays code. An unclosed
        fence runs to the end of the body, as in Markdown.

        Args:
            lines (list[str]): The LF-normalized body lines.

        Returns:
            tuple[str, Optional[str]]: The subject, and the excerpt or ``None`` when there is none.
        """
        subject_parts: list[str] = []
        blocks: list[str] = []
        index: int = 0
        while index < len(lines):
            start: int = index
            fence: Optional[re.Match[str]] = _FENCE_OPENING.match(lines[index])
            index += 1
            if fence is not None:
                while index < len(lines) and not cls._closes_fence(line=lines[index], marker=fence[1]):
                    index += 1
                index = min(index + 1, len(lines))
                blocks.append("\n".join(lines[start:index]))
            elif cls._is_quote_line(line=lines[start]):
                while index < len(lines) and cls._is_quote_line(line=lines[index]):
                    index += 1
                blocks.append(cls._unquote(lines=lines[start:index]))
            elif lines[start].strip():
                subject_parts.append(lines[start].strip())
        excerpt: str = "\n\n".join(block for block in blocks if block)
        return " ".join(subject_parts), excerpt or None

    @staticmethod
    def _closes_fence(*, line: str, marker: str) -> bool:
        """Return whether a line closes the fence that ``marker`` opened."""
        closing: str = line.strip()
        indent: int = len(line) - len(line.lstrip(" "))
        return indent <= 3 and len(closing) >= len(marker) and not closing.strip(marker[0])

    @staticmethod
    def _is_quote_line(*, line: str) -> bool:
        """Return whether a line starts with up to three spaces and ``>``."""
        indent: int = len(line) - len(line.lstrip(" "))
        return indent <= 3 and line[indent:].startswith(">")

    @staticmethod
    def _unquote(*, lines: list[str]) -> str:
        """Remove the quote markers of one block and its outer blank lines."""
        block: list[str] = [line.lstrip(" ")[1:].removeprefix(" ") for line in lines]
        while block and not block[0].strip():
            block.pop(0)
        while block and not block[-1].strip():
            block.pop()
        return "\n".join(block)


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
