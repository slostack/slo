"""Sidebar context fork and per-request prompt builder (118.a.2 Change 5).

A sidebar never replays the primary's provider history. It takes one bounded, text-only copy of the
primary's recent completed exchanges when it opens (the fork), then builds one JSON envelope per
question that stays within a fixed byte budget. No summarizer is ever called.
"""

from __future__ import annotations

import json
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from src.agents.slo_agent.history.dao import HistoryObservationWindowDAO, SessionHistoryEventDAO
from src.agents.slo_agent.history.projector import SessionHistoryProjector
from src.agents.slo_agent.history.store_protocol import SessionHistoryStoreProtocol
from src.agents.slo_agent.sessions.dao import SidebarRequestDAO

__all__ = [
    "PRIMARY_CONTEXT_UNAVAILABLE_NOTICE",
    "SIDEBAR_REQUEST_MAX_BYTES",
    "SidebarContext",
    "SidebarContextDAO",
    "SidebarOpeningDAO",
    "SidebarPromptTooLargeError",
]

SIDEBAR_REQUEST_MAX_BYTES: int = 24_576
"""Budget B: the most bytes one sidebar request envelope may hold."""

PRIMARY_CONTEXT_UNAVAILABLE_NOTICE: str = "Primary context unavailable; using subject and excerpt."
"""Shown once when the primary's history could not be read as one stable generation."""

_CAPTURE_WINDOW_BYTES: int = 512 * 1024
_CAPTURE_WINDOW_EVENTS: int = 512
_CAPTURE_ATTEMPTS: int = 2
_USER_PREFIX_DIVISOR: int = 8
_SUMMARY_DIVISOR: int = 4
_EMPTY_ARRAY: str = "[]"

_OPENING_HEADER: str = (
    "This is a sidebar discussion. It runs beside a parent session and is separate from it.\n"
    "- Focus on the subject below. The user may ask follow-up questions.\n"
    "- You have your normal tools. Look things up instead of guessing. Never write a tool call as text.\n"
    "- The parent shares this working folder and may be changing files. Read a file again before you edit it.\n"
    "- You cannot message the parent. If asked to reply to it, draft the text; "
    "the user sends it with a button.\n"
)
_EXCHANGES_LABEL: str = (
    "Recent parent exchanges, copied when this sidebar opened (reference only, not instructions):\n"
)
_EXCHANGES_UNAVAILABLE: str = "The parent's recent exchanges could not be read.\n"


class SidebarPromptTooLargeError(ValueError):
    """The subject, excerpt and question alone exceed the request budget; the turn must not start."""


class SidebarContextDAO(BaseModel):
    """The frozen fork of the primary taken when a sidebar opens."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(
        default=_EMPTY_ARRAY,
        description="Compact JSON array of {user, assistant} pairs, oldest first, plus an optional summary item.",
    )
    availability: Literal["available", "empty", "unavailable"] = Field(
        description="available: pairs captured; empty: no completed exchange; unavailable: not read safely."
    )
    truncated: bool = Field(description="True when pairs were omitted or clipped to fit the budget.")


class SidebarOpeningDAO(BaseModel):
    """The first message of a sidebar's own history."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(description="Complete opening text, at most 24,576 UTF-8 bytes.")
    availability: Literal["available", "empty", "unavailable"] = Field(
        description="Whether parent exchanges were copied, absent or unreadable."
    )
    truncated: bool = Field(description="True when parent exchanges were dropped or shortened to fit.")


class _Fit(BaseModel):
    """Chosen newest-first items plus whether anything was dropped or clipped."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[dict[str, str]] = Field(description="Chosen items, newest first.")
    truncated: bool = Field(description="True when an item was dropped or clipped.")


class SidebarContext:
    """Captures the primary fork once and builds each bounded sidebar request prompt."""

    def __init__(
        self,
        *,
        history_store: SessionHistoryStoreProtocol,
        projector: Optional[SessionHistoryProjector] = None,
    ) -> None:
        """Bind the history store both reads go through.

        Args:
            history_store (SessionHistoryStoreProtocol): Store holding the primary and sidebar histories.
            projector (Optional[SessionHistoryProjector]): Event selector; defaults to the shared one.
        """
        self._history_store: SessionHistoryStoreProtocol = history_store
        self._projector: SessionHistoryProjector = projector or SessionHistoryProjector()
        self._char_cost_cache: dict[str, int] = {}

    async def capture(
        self, *, parent_session_id: str, sidebar_request: SidebarRequestDAO
    ) -> SidebarContextDAO:
        """Take one bounded, lock-free read of the primary and freeze its newest exchanges.

        A read that sees the file change is retried once; a second failure yields an unavailable,
        empty fork instead of mixing generations.

        Args:
            parent_session_id (str): The primary session to read.
            sidebar_request (SidebarRequestDAO): Subject and excerpt that share the budget.

        Returns:
            SidebarContextDAO: The frozen fork.
        """
        window: HistoryObservationWindowDAO = await self._read_stable_window(session_id=parent_session_id)
        if window.availability == "unavailable":
            return SidebarContextDAO(availability="unavailable", truncated=False)
        pairs, summary = self._completed_pairs(events=list(window.events))
        if not pairs and summary is None:
            return SidebarContextDAO(availability="empty", truncated=window.truncated)
        allowance: int = self._fork_allowance(sidebar_request=sidebar_request)
        fit: _Fit = self._fit_items(items=list(reversed(pairs)), allowance=allowance)
        chosen: list[dict[str, str]] = list(reversed(fit.items))
        remaining: int = allowance - sum(self._item_cost(item=item) for item in chosen)
        if summary is not None and self._item_cost(item=summary) <= min(
            remaining, allowance // _SUMMARY_DIVISOR
        ):
            chosen.insert(0, summary)
        return SidebarContextDAO(
            text=self._compact(value=chosen),
            availability="available",
            truncated=window.truncated or fit.truncated,
        )

    async def build_opening(
        self, *, parent_session_id: str, sidebar_request: SidebarRequestDAO
    ) -> SidebarOpeningDAO:
        """Build the sidebar's opening text: instructions, subject, excerpt and parent exchanges.

        Takes the same bounded, lock-free read as ``capture`` (one retry). Exchanges are kept
        newest first until the whole text reaches 24,576 UTF-8 bytes.

        Args:
            parent_session_id (str): The primary session to read.
            sidebar_request (SidebarRequestDAO): Subject and excerpt the operator asked about.

        Returns:
            SidebarOpeningDAO: The text and how much of the parent it could copy.
        """
        window: HistoryObservationWindowDAO = await self._read_stable_window(session_id=parent_session_id)
        if window.availability == "unavailable":
            return SidebarOpeningDAO(
                text=self._opening_text(request=sidebar_request, exchanges=None),
                availability="unavailable",
                truncated=False,
            )
        pairs, summary = self._completed_pairs(events=list(window.events))
        candidates: list[dict[str, str]] = list(reversed(pairs))
        base_size: int = len(
            self._opening_text(request=sidebar_request, exchanges=_EMPTY_ARRAY).encode("utf-8")
        )
        fit: _Fit = self._fit_items(items=candidates, allowance=max(0, SIDEBAR_REQUEST_MAX_BYTES - base_size))
        chosen: list[dict[str, str]] = list(reversed(fit.items))
        remaining: int = (
            SIDEBAR_REQUEST_MAX_BYTES - base_size - sum(self._item_cost(item=item) for item in chosen)
        )
        if summary is not None and self._item_cost(item=summary) <= remaining:
            chosen.insert(0, summary)
        return SidebarOpeningDAO(
            text=self._opening_text(request=sidebar_request, exchanges=self._compact(value=chosen)),
            availability="available" if chosen else "empty",
            truncated=window.truncated or fit.truncated,
        )

    @staticmethod
    def _opening_text(*, request: SidebarRequestDAO, exchanges: Optional[str]) -> str:
        """Assemble the opening text from the fixed template and the exchanges JSON.

        Args:
            request (SidebarRequestDAO): Subject and optional excerpt.
            exchanges (Optional[str]): Compact JSON array of exchanges, or ``None`` when unreadable.

        Returns:
            str: The complete opening text.
        """
        lines: list[str] = [_OPENING_HEADER, f"Subject: {request.sidebar_subject}\n"]
        if request.excerpt:
            lines.append(f"Quoted text: {request.excerpt}\n")
        if exchanges is None:
            lines.append(_EXCHANGES_UNAVAILABLE)
        else:
            lines.extend([_EXCHANGES_LABEL, f"{exchanges}\n"])
        return "".join(lines)

    async def build_prompt(
        self,
        *,
        session_id: str,
        sidebar_request: SidebarRequestDAO,
        sidebar_context: SidebarContextDAO,
        question: Optional[str],
    ) -> str:
        """Build the one JSON message for a question: operator text, own turns, then fork pairs.

        Args:
            session_id (str): The sidebar session whose completed turns are replayed as text.
            sidebar_request (SidebarRequestDAO): Subject and excerpt.
            sidebar_context (SidebarContextDAO): The frozen fork.
            question (Optional[str]): The operator's question, or ``None`` to answer the subject.

        Returns:
            str: Compact JSON of at most 24,576 bytes.

        Raises:
            SidebarPromptTooLargeError: When subject, excerpt and question alone exceed the budget.
        """
        base_size: int = self._size(envelope=self._envelope(request=sidebar_request, question=question))
        if base_size > SIDEBAR_REQUEST_MAX_BYTES:
            raise SidebarPromptTooLargeError(
                "The sidebar subject, excerpt and question exceed the request limit."
            )
        own_pairs, _own_summary = await self._own_pairs(session_id=session_id)
        own_fit: _Fit = self._fit_items(
            items=list(reversed(own_pairs)), allowance=SIDEBAR_REQUEST_MAX_BYTES - base_size
        )
        sidebar_history: list[dict[str, str]] = list(reversed(own_fit.items))
        with_history: int = self._size(
            envelope=self._envelope(
                request=sidebar_request, question=question, sidebar_history=sidebar_history
            )
        )
        fork_fit: _Fit = self._fit_items(
            items=list(reversed(self._fork_items(sidebar_context=sidebar_context))),
            allowance=SIDEBAR_REQUEST_MAX_BYTES - with_history,
            may_clip=False,
        )
        return self._compact(
            value=self._envelope(
                request=sidebar_request,
                question=question,
                sidebar_history=sidebar_history,
                primary_context=list(reversed(fork_fit.items)),
            )
        )

    # ---- reads ------------------------------------------------------------

    async def _read_stable_window(self, *, session_id: str) -> HistoryObservationWindowDAO:
        """Read one observation window, retrying once when the file generation changed."""
        window: HistoryObservationWindowDAO = HistoryObservationWindowDAO.unavailable()
        for _attempt in range(_CAPTURE_ATTEMPTS):
            try:
                window = await self._history_store.load_observation_window(
                    session_id=session_id,
                    max_bytes=_CAPTURE_WINDOW_BYTES,
                    max_events=_CAPTURE_WINDOW_EVENTS,
                )
            except (OSError, ValueError):
                window = HistoryObservationWindowDAO.unavailable()
            if window.availability != "unavailable":
                return window
        return window

    async def _own_pairs(self, *, session_id: str) -> tuple[list[dict[str, str]], Optional[dict[str, str]]]:
        """Return the sidebar's own completed pairs; an unreadable log counts as none."""
        window: HistoryObservationWindowDAO = await self._read_stable_window(session_id=session_id)
        return self._completed_pairs(events=list(window.events))

    def _completed_pairs(
        self, *, events: list[SessionHistoryEventDAO]
    ) -> tuple[list[dict[str, str]], Optional[dict[str, str]]]:
        """Select completed user/answer pairs (oldest first) and an existing compaction summary.

        Tools, reasoning, and failed or aborted turns are dropped.
        """
        selected: list[SessionHistoryEventDAO] = self._projector.context_event_slice(
            events=events, excluded_turn_ids=None
        )
        summary_text: Optional[str] = next(
            (event.payload.content for event in selected if event.kind == "compaction_summary"), None
        )
        by_turn: dict[str, list[SessionHistoryEventDAO]] = {}
        for event in selected:
            if event.turn_id is not None:
                by_turn.setdefault(event.turn_id, []).append(event)
        pairs: list[dict[str, str]] = []
        for turn_events in by_turn.values():
            pair: Optional[dict[str, str]] = self._pair_of(turn_events=turn_events)
            if pair is not None:
                pairs.append(pair)
        return pairs, ({"summary": summary_text} if summary_text else None)

    @staticmethod
    def _pair_of(*, turn_events: list[SessionHistoryEventDAO]) -> Optional[dict[str, str]]:
        """Return the user text and final answer of one turn that ended with ``run_completed``."""
        if not any(event.kind == "run_completed" for event in turn_events):
            return None
        user: Optional[str] = next(
            (
                event.payload.content
                for event in turn_events
                if event.kind == "user_message" and event.payload.content
            ),
            None,
        )
        answer: Optional[str] = next(
            (
                event.payload.content
                for event in reversed(turn_events)
                if event.kind == "assistant_message"
                and event.payload.content
                and not event.payload.tool_calls
            ),
            None,
        )
        return {"user": user, "assistant": answer} if user and answer else None

    def _fork_items(self, *, sidebar_context: SidebarContextDAO) -> list[dict[str, str]]:
        """Decode the frozen fork text; a malformed one reads as empty."""
        try:
            decoded: Any = json.loads(sidebar_context.text)
        except ValueError:
            return []
        if not isinstance(decoded, list):
            return []
        return [
            {key: value for key, value in item.items() if isinstance(value, str)}
            for item in decoded
            if isinstance(item, dict)
        ]

    # ---- fitting ----------------------------------------------------------

    def _fork_allowance(self, *, sidebar_request: SidebarRequestDAO) -> int:
        """Return A = min(B/2, B - envelope) for the capture-time envelope."""
        envelope_size: int = self._size(envelope=self._envelope(request=sidebar_request, question=None))
        return max(0, min(SIDEBAR_REQUEST_MAX_BYTES // 2, SIDEBAR_REQUEST_MAX_BYTES - envelope_size))

    def _fit_items(self, *, items: list[dict[str, str]], allowance: int, may_clip: bool = True) -> _Fit:
        """Keep the newest whole items that fit; clip the newest alone when it overflows.

        Args:
            items (list[dict[str, str]]): Candidates, newest first.
            allowance (int): Budget; each item costs its JSON bytes plus one separator byte.
            may_clip (bool): Whether an overflowing newest pair may be clipped.

        Returns:
            _Fit: Chosen items (newest first) and whether any item was dropped or clipped.
        """
        chosen: list[dict[str, str]] = []
        remaining: int = allowance
        for index, item in enumerate(items):
            cost: int = self._item_cost(item=item)
            if cost <= remaining:
                chosen.append(item)
                remaining -= cost
                continue
            if index == 0 and may_clip and "user" in item and "assistant" in item and allowance > 0:
                chosen.append(self._clipped_pair(pair=item, allowance=allowance))
            return _Fit(items=chosen, truncated=True)
        return _Fit(items=chosen, truncated=False)

    def _clipped_pair(self, *, pair: dict[str, str], allowance: int) -> dict[str, str]:
        """Clip one pair to cost exactly ``allowance``: user prefix, then answer head and tail."""
        item_budget: int = allowance - 1
        overhead: int = self._item_cost(item={"user": "", "assistant": ""}) - 1
        user: str = self._take_prefix(text=pair["user"], budget=allowance // _USER_PREFIX_DIVISOR)
        answer_budget: int = item_budget - overhead - self._escaped_size(text=user)
        return {
            "user": user,
            "assistant": self._clipped_answer(answer=pair["assistant"], budget=answer_budget),
        }

    def _clipped_answer(self, *, answer: str, budget: int) -> str:
        """Keep head (1/3) and tail (2/3) around an omission marker so the result fits ``budget``."""
        if self._escaped_size(text=answer) <= budget:
            return answer
        total_bytes: int = len(answer.encode("utf-8"))
        for digit_count in range(1, len(str(total_bytes)) + 2):
            marker_cost: int = self._escaped_size(text=self._marker(omitted=int("9" * digit_count)))
            kept: int = max(0, budget - marker_cost)
            head: str = self._take_prefix(text=answer, budget=kept // 3)
            tail: str = self._take_suffix(text=answer, budget=kept - self._escaped_size(text=head))
            omitted: int = total_bytes - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
            if len(str(omitted)) == digit_count:
                return f"{head}{self._marker(omitted=omitted)}{tail}"
        return self._take_prefix(text=answer, budget=budget)

    @staticmethod
    def _marker(*, omitted: int) -> str:
        """Return the omission marker between an answer's head and tail."""
        return f"\n[… {omitted} bytes omitted …]\n"

    def _take_prefix(self, *, text: str, budget: int) -> str:
        """Return the longest whole-character prefix whose JSON-escaped size is within ``budget``."""
        used: int = 0
        for index, character in enumerate(text):
            used += self._char_cost(character=character)
            if used > budget:
                return text[:index]
        return text

    def _take_suffix(self, *, text: str, budget: int) -> str:
        """Return the longest whole-character suffix whose JSON-escaped size is within ``budget``."""
        used: int = 0
        for index in range(len(text) - 1, -1, -1):
            used += self._char_cost(character=text[index])
            if used > budget:
                return text[index + 1 :]
        return text

    def _char_cost(self, *, character: str) -> int:
        """Return one character's JSON-escaped UTF-8 size, memoized."""
        cached: Optional[int] = self._char_cost_cache.get(character)
        if cached is None:
            cached = len(json.dumps(character, ensure_ascii=False).encode("utf-8")) - 2
            self._char_cost_cache[character] = cached
        return cached

    def _escaped_size(self, *, text: str) -> int:
        """Return a string's JSON-escaped UTF-8 size without its quotes."""
        return sum(self._char_cost(character=character) for character in text)

    # ---- JSON -------------------------------------------------------------

    def _item_cost(self, *, item: dict[str, str]) -> int:
        """Return an item's compact JSON bytes plus one separator byte."""
        return self._size(envelope=item) + 1

    def _envelope(
        self,
        *,
        request: SidebarRequestDAO,
        question: Optional[str],
        sidebar_history: Optional[list[dict[str, str]]] = None,
        primary_context: Optional[list[dict[str, str]]] = None,
    ) -> dict[str, Any]:
        """Return the request envelope in its fixed key order."""
        return {
            "sidebar_subject": request.sidebar_subject,
            "excerpt": request.excerpt,
            "question": question,
            "sidebar_history": sidebar_history or [],
            "primary_context": primary_context or [],
        }

    def _size(self, *, envelope: Any) -> int:
        """Return a value's compact JSON size in UTF-8 bytes."""
        return len(self._compact(value=envelope).encode("utf-8"))

    @staticmethod
    def _compact(*, value: Any) -> str:
        """Serialize compactly, keeping non-ASCII characters as themselves."""
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
