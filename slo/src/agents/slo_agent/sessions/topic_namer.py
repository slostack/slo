"""Generated session topics for the desktop sidebar (113.a.2.7 §5).

A topic is a short name stored as ``topic_name`` in ``session.json``. It is never
a ``session_name``: a user's ``/rename`` always wins, and topics are not unique.
"""

from __future__ import annotations

import asyncio
import os
from typing import Optional, Protocol

from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryMetadataDAO,
)
from src.agents.slo_agent.history.store_protocol import SessionHistoryStoreProtocol
from config.logger import log_warning

__all__ = [
    "SessionTopicNamer",
    "TopicNamingSession",
    "clean_topic",
    "fallback_topic",
    "topic_naming_enabled",
]

TOPIC_NAMING_ENV_VAR: str = "SLO_TOPIC_NAMING"
"""Set to ``off`` to stop sessions spending one model call on a generated topic."""

TOPIC_MAX_WORDS: int = 6
TOPIC_MAX_CHARACTERS: int = 60
TOPIC_INPUT_MAX_CHARACTERS: int = 2_000
TOPIC_MAX_OUTPUT_TOKENS: int = 1_024
"""Output cap of the topic call. The call runs at the session's reasoning level (no per-call
override exists), and reasoning tokens count against the cap, so it leaves room for them."""

_CLAUDE_BRIDGE_MODEL_PREFIX: str = "claude-bridge:"

_TOPIC_SYSTEM_PROMPT: str = (
    "You name a conversation between a user and a coding assistant. Reply with a topic of at most "
    f"{TOPIC_MAX_WORDS} words, as plain text: no quotes, no trailing punctuation, no explanation."
)

_SURROUNDING_NOISE: str = " \t\r\n\"'`*#.,;:!?-"


class TopicNamingSession(Protocol):
    """What the namer needs from a session: identity, its store and a one-shot completion."""

    @property
    def session_id(self) -> str:
        """Return the session id."""
        ...

    @property
    def active_model_name(self) -> str:
        """Return the session's current model route."""
        ...

    @property
    def history_store(self) -> Optional[SessionHistoryStoreProtocol]:
        """Return the session's history store, or ``None`` when history is off."""
        ...

    async def complete_text_once(self, *, system_prompt: str, user_text: str, max_output_tokens: int) -> str:
        """Ask the session's current model for one tool-free completion."""
        ...


def topic_naming_enabled() -> bool:
    """Return whether owners should name unnamed sessions (on unless ``SLO_TOPIC_NAMING=off``).

    Returns:
        bool: ``False`` when the environment switch is ``off``, ``0`` or ``false``.
    """
    return os.environ.get(TOPIC_NAMING_ENV_VAR, "on").strip().lower() not in {"off", "0", "false"}


def clean_topic(*, text: str) -> str:
    """Normalise model output into a topic.

    Args:
        text (str): Raw model text.

    Returns:
        str: Single-line text without surrounding quotes or punctuation, spaces
            collapsed, at most 60 characters; empty when nothing usable remains.
    """
    first_line: str = text.strip().splitlines()[0] if text.strip() else ""
    collapsed: str = " ".join(first_line.split()).strip(_SURROUNDING_NOISE)
    return collapsed[:TOPIC_MAX_CHARACTERS].strip(_SURROUNDING_NOISE)


def fallback_topic(*, first_user_message: str) -> str:
    """Build the topic used when the model gives nothing: the message's first words.

    Args:
        first_user_message (str): The session's first user message.

    Returns:
        str: The first line cut to 6 words and cleaned; empty for a blank message.
    """
    stripped: str = first_user_message.strip()
    first_line: str = stripped.splitlines()[0] if stripped else ""
    return clean_topic(text=" ".join(first_line.split()[:TOPIC_MAX_WORDS]))


class SessionTopicNamer:
    """Names an unnamed session once, off the poll task.

    WHAT: asks the session's model for a topic from the first question and answer,
        then stores it as ``topic_name``. Failure falls back to the first words of
        the question and is logged, never raised. A Claude bridge session is named
        from the first words alone: a one-shot there starts a second native Claude session.
    WHO: ``ChannelPoller`` calls ``schedule`` after each completed run.
    WHEN: only while the session has neither ``session_name`` nor ``topic_name``.
    """

    def __init__(self, *, session: TopicNamingSession) -> None:
        """Bind the session to name.

        Args:
            session (TopicNamingSession): Session whose first turn becomes its topic.
        """
        self._session: TopicNamingSession = session
        self._tasks: set["asyncio.Task[None]"] = set()

    def schedule(self) -> None:
        """Start naming in a tracked background task; a no-op while one is in flight."""
        if self._tasks or self._session.history_store is None:
            return
        task: "asyncio.Task[None]" = asyncio.create_task(self._name_if_needed())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        """Cancel naming in flight and wait for it to end."""
        tasks: list["asyncio.Task[None]"] = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def wait_idle(self) -> None:
        """Wait until no naming task is in flight."""
        await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _name_if_needed(self) -> None:
        """Name the session when it has no name and no topic; log any failure."""
        store: Optional[SessionHistoryStoreProtocol] = self._session.history_store
        if store is None:
            return
        try:
            topic: str = await self._build_topic(store=store)
            if topic:
                await self._store_topic(store=store, topic=topic)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 -- naming is best effort and must never reach the run
            log_warning(msg=f"session topic naming failed: {type(error).__name__}")

    async def _build_topic(self, *, store: SessionHistoryStoreProtocol) -> str:
        """Build the topic from the first question and answer; empty when naming is not needed.

        Args:
            store (SessionHistoryStoreProtocol): The session's history store.

        Returns:
            str: The model's topic or the fallback; empty when the session already has a name
                or a topic, or has no question yet.
        """
        metadata: SessionHistoryMetadataDAO = await store.read_metadata(session_id=self._session.session_id)
        if metadata.session_name is not None or metadata.topic_name is not None:
            return ""
        events: list[SessionHistoryEventDAO] = await store.load_events(session_id=self._session.session_id)
        question: str = self._first_content(events=events, kind="user_message")
        if not question:
            return ""
        answer: str = self._first_content(events=events, kind="assistant_message")
        topic: str = await self._ask_model(question=question, answer=answer)
        return topic or fallback_topic(first_user_message=question)

    async def _store_topic(self, *, store: SessionHistoryStoreProtocol, topic: str) -> None:
        """Write the topic; a write in flight is finished even when naming is cancelled.

        The store frees its lock when a caller is cancelled while its worker thread may still
        rewrite ``session.json``, so an abandoned write could overwrite a later metadata change.

        Args:
            store (SessionHistoryStoreProtocol): The session's history store.
            topic (str): Topic to persist.
        """
        write: "asyncio.Task[None]" = asyncio.ensure_future(
            store.update_session_metadata(session_id=self._session.session_id, topic_name=topic)
        )
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            raise

    async def _ask_model(self, *, question: str, answer: str) -> str:
        """Ask the model for a topic; empty when it fails, says nothing usable, or is a Claude bridge.

        Args:
            question (str): First user message.
            answer (str): First assistant answer, possibly empty.

        Returns:
            str: Cleaned topic, or empty to request the fallback.
        """
        if self._session.active_model_name.startswith(_CLAUDE_BRIDGE_MODEL_PREFIX):
            return ""
        try:
            raw: str = await self._session.complete_text_once(
                system_prompt=_TOPIC_SYSTEM_PROMPT,
                user_text=f"User:\n{question}\n\nAssistant:\n{answer}",
                max_output_tokens=TOPIC_MAX_OUTPUT_TOKENS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 -- a provider failure selects the fallback
            log_warning(msg=f"session topic model call failed: {type(error).__name__}")
            return ""
        return clean_topic(text=raw)

    @staticmethod
    def _first_content(*, events: list[SessionHistoryEventDAO], kind: HistoryEventKind) -> str:
        """Return the first event of ``kind``'s text, cut to 2,000 characters.

        Args:
            events (list[SessionHistoryEventDAO]): Session history.
            kind (HistoryEventKind): Event kind to look for.

        Returns:
            str: The text, or empty when there is none.
        """
        for event in events:
            if event.kind == kind and event.payload.content:
                return event.payload.content[:TOPIC_INPUT_MAX_CHARACTERS]
        return ""
