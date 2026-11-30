"""TurnRunner port, its outcome DAO and the outcome tracker (108.1, 113.a.2.4).

A ``TurnRunner`` runs one accepted prompt row as one agent turn. The TUI
provides one production implementation and the session host another; tests
inject recording stubs through the poller's constructor. Both runners fold
their stream events and errors through ``TurnOutcomeTracker``, so the terminal
mapping has one owner.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal, Optional, Protocol

from pydantic import BaseModel, Field

from src.agents.slo_agent.events.stream import AgentStreamEventDAO, StreamEventKind
from src.channels.dao import ChannelMessageDAO

__all__ = [
    "FAILED_RUN_EVENT_KINDS",
    "TurnOutcomeDAO",
    "TurnOutcomeTracker",
    "TurnRunner",
    "TurnStatus",
    "format_turn_error",
]

TurnStatus = Literal["completed", "failed", "aborted", "not_started"]

FAILED_RUN_EVENT_KINDS: frozenset[StreamEventKind] = frozenset({"run_failed", "recovery_exhausted"})
"""Stream events that end a run as failed; a runner uses them to avoid repeating the error."""

_ERROR_LINE_CHARACTER_CAP: int = 300


class TurnOutcomeDAO(BaseModel):
    """How one channel-driven turn ended."""

    status: TurnStatus = Field(
        description="How the turn ended; 'not_started' means invoke() never yielded an event."
    )
    final_text: str = Field(
        default="",
        description="Last assistant text of the run, used as the reply contents.",
    )
    error: Optional[str] = Field(
        default=None,
        description="Short error line when the turn failed or did not start.",
    )


class TurnOutcomeTracker:
    """Folds one turn's stream events and errors into its ``TurnOutcomeDAO``.

    WHAT: maps terminal stream events and raised errors to a status, final text and
    error line. Non-terminal events leave the outcome unchanged. The last recorded
    status wins; the error line and final text keep the values the last event set.
    WHO: ``TuiTurnRunner`` and the session host's ``HostTurnRunner`` create one per turn.
    WHEN: created before the stream opens; ``outcome()`` is read once after it ends.
    """

    def __init__(self) -> None:
        """Start with the status a turn has before any event: ``not_started``."""
        self._status: TurnStatus = "not_started"
        self._final_text: str = ""
        self._error: Optional[str] = None

    def observe(self, *, event: AgentStreamEventDAO) -> None:
        """Record one stream event; only terminal events change the outcome.

        Args:
            event (AgentStreamEventDAO): The next event the turn's stream yielded.
        """
        match event.kind:
            case "run_completed":
                self._status = "completed"
                self._final_text = event.content or ""
            case "run_aborted":
                self._status = "aborted"
            case "run_failed" | "recovery_exhausted":
                self._status = "failed"
                self._error = event.content or "run failed"

    def record_cancelled(self) -> None:
        """Record that the turn was cancelled before a terminal event arrived."""
        self._status = "aborted"

    def record_error(self, *, started: bool, error: BaseException) -> None:
        """Record an error that escaped the stream.

        Args:
            started (bool): ``True`` when the stream yielded at least one event before
                the error; such a turn is ``failed``, otherwise ``not_started``.
            error (BaseException): The exception the stream raised.
        """
        self._status = "failed" if started else "not_started"
        self._error = format_turn_error(error=error)

    def outcome(self) -> TurnOutcomeDAO:
        """Return the outcome recorded so far.

        Returns:
            TurnOutcomeDAO: The status, final text and error line for the turn.
        """
        return TurnOutcomeDAO(status=self._status, final_text=self._final_text, error=self._error)


def format_turn_error(*, error: BaseException) -> str:
    """Render one raised error as the single error line a turn reports.

    Configuration errors (``ValueError``) keep their text under a fixed prefix. Other
    errors show ``<ExcType>: <first line>``, capped at 300 characters, except provider
    rate-limit errors whose message is already user-ready. The text reaches channel
    replies, so every runner must produce it through this one function.

    Args:
        error (BaseException): The exception to render.

    Returns:
        str: The error line for ``TurnOutcomeDAO.error``.
    """
    if isinstance(error, ValueError):
        return f"configuration error: {error}"
    body: str = str(error) or repr(error)
    first_line: str = body.split(sep="\n", maxsplit=1)[0]
    if len(first_line) > _ERROR_LINE_CHARACTER_CAP:
        first_line = f"{first_line[:_ERROR_LINE_CHARACTER_CAP]}…"
    if _is_user_ready_provider_error(error=error):
        return first_line
    return f"{type(error).__name__}: {first_line}"


def _is_user_ready_provider_error(*, error: BaseException) -> bool:
    """Return ``True`` for provider errors whose message needs no type prefix.

    Args:
        error (BaseException): The exception under inspection.

    Returns:
        bool: ``True`` when the error is an ``openai.RateLimitError``.
    """
    try:
        from openai import RateLimitError
    except ImportError:
        return False
    return isinstance(error, RateLimitError)


class TurnRunner(Protocol):
    """Runs one channel prompt row as one agent turn."""

    async def run(
        self,
        *,
        message: ChannelMessageDAO,
        on_started: Callable[[], Awaitable[None]],
    ) -> TurnOutcomeDAO:
        """Run the message and report the outcome.

        Implementations must call ``on_started()`` once the underlying
        ``invoke()`` has yielded its first event; the poller uses that
        callback to stamp ``accepted_at``.

        Args:
            message (ChannelMessageDAO): The accepted prompt row to run.
            on_started (Callable[[], Awaitable[None]]): First-event callback.

        Returns:
            TurnOutcomeDAO: How the run ended and its final text.
        """
        ...
