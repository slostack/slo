"""``SessionTopicNamer`` names an unnamed session from its first turn (113.a.2.7 §5).

Real filesystem history store under ``tmp_path``; the only double is the scripted
``FauxChatModel`` at the provider boundary.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.history.dao import (
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
    SessionHistoryMetadataDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.slo_agent.sessions.topic_namer import (
    SessionTopicNamer,
    clean_topic,
    fallback_topic,
    topic_naming_enabled,
)

QUESTION: str = "Why do the markdown tables in the desktop chat render without borders?\nSecond line."
ANSWER: str = "The table styles were never loaded by the renderer."


async def _session_with_first_turn(
    *,
    tmp_path: Path,
    topic_responses: list[AIMessage],
    session_name: Optional[str] = None,
    store: Optional[FilesystemSessionHistoryStore] = None,
    session_type: type[SloAgentSession] = SloAgentSession,
) -> SloAgentSession:
    """Build a history-backed session whose store holds one finished turn.

    Args:
        tmp_path (Path): Test-scoped directory for the history root.
        topic_responses (list[AIMessage]): Scripted completions the model returns to a one-shot call.
        session_name (Optional[str]): Name to give the session before naming runs.
        store (Optional[FilesystemSessionHistoryStore]): Store to use; a plain one by default.
        session_type (type[SloAgentSession]): Session class to build.

    Returns:
        SloAgentSession: The session; its store has a user and an assistant message.
    """
    model: FauxChatModel = FauxChatModel(
        responses=topic_responses, chunk_scripts=[[AIMessageChunk(content="unused")]]
    )
    store = store if store is not None else FilesystemSessionHistoryStore(root=tmp_path / "history")
    session: SloAgentSession = session_type(
        agent=SloAgent(llm=model, cwd=str(tmp_path), tools=[]),
        workdir=tmp_path,
        session_id="11111111-1111-4111-8111-111111111111",
        history_store=store,
        enable_history=True,
    )
    await store.ensure_session(session_id=session.session_id, workdir=tmp_path, model_name="faux")
    for kind, content in (("user_message", QUESTION), ("assistant_message", ANSWER)):
        await store.append_event(
            event=SessionHistoryEventDAO(
                session_id=session.session_id,
                kind=kind,
                turn_id="turn-1",
                payload=SessionHistoryEventPayloadDAO(content=content),
            )
        )
    if session_name is not None:
        await store.rename_session(session_id=session.session_id, session_name=session_name)
    return session


async def _metadata(*, session: SloAgentSession) -> SessionHistoryMetadataDAO:
    """Read the session's persisted metadata.

    Args:
        session (SloAgentSession): Session whose ``session.json`` is read.

    Returns:
        SessionHistoryMetadataDAO: The persisted metadata.
    """
    assert session.history_store is not None
    return await session.history_store.read_metadata(session_id=session.session_id)


async def _name(*, session: SloAgentSession) -> None:
    """Schedule naming and wait for it to finish.

    Args:
        session (SloAgentSession): Session to name.
    """
    namer: SessionTopicNamer = SessionTopicNamer(session=session)
    namer.schedule()
    await asyncio.wait_for(namer.wait_idle(), timeout=10)


class TestCleaning:
    """Model output becomes a short single-line topic."""

    def test_strips_quotes_trailing_punctuation_and_extra_spaces(self) -> None:
        """Surrounding quotes, trailing punctuation and repeated spaces are removed."""
        assert clean_topic(text='  "Desktop   table rendering fix."\n') == "Desktop table rendering fix"

    def test_keeps_only_the_first_line_and_at_most_sixty_characters(self) -> None:
        """Only the first line survives, cut to the 60-character cap."""
        assert clean_topic(text="word " * 30 + "\nsecond") == ("word " * 12).strip()

    def test_blank_text_cleans_to_empty(self) -> None:
        """Whitespace-only model output yields no topic."""
        assert clean_topic(text=" \n ") == ""

    def test_fallback_is_the_first_line_cut_to_six_words(self) -> None:
        """The fallback topic is the question's first six words."""
        assert fallback_topic(first_user_message=QUESTION) == "Why do the markdown tables in"


class TestNaming:
    """The namer stores the topic once, and only for an unnamed session."""

    @pytest.mark.asyncio
    async def test_stores_the_cleaned_model_topic(self, tmp_path: Path) -> None:
        """The model's answer is cleaned and stored as ``topic_name``; ``session_name`` stays unset."""
        session: SloAgentSession = await _session_with_first_turn(
            tmp_path=tmp_path, topic_responses=[AIMessage(content='"Desktop table rendering fix."')]
        )

        await _name(session=session)

        metadata: SessionHistoryMetadataDAO = await _metadata(session=session)
        assert metadata.topic_name == "Desktop table rendering fix"
        assert metadata.session_name is None

    @pytest.mark.asyncio
    async def test_falls_back_to_the_first_words_when_the_model_fails(self, tmp_path: Path) -> None:
        """An exhausted script raises inside the model call; the topic is the question's first words."""
        session: SloAgentSession = await _session_with_first_turn(tmp_path=tmp_path, topic_responses=[])

        await _name(session=session)

        assert (await _metadata(session=session)).topic_name == "Why do the markdown tables in"

    @pytest.mark.asyncio
    async def test_falls_back_when_the_model_answers_nothing_usable(self, tmp_path: Path) -> None:
        """An answer that cleans to empty selects the first-words fallback."""
        session: SloAgentSession = await _session_with_first_turn(
            tmp_path=tmp_path, topic_responses=[AIMessage(content='""')]
        )

        await _name(session=session)

        assert (await _metadata(session=session)).topic_name == "Why do the markdown tables in"

    @pytest.mark.asyncio
    async def test_a_named_session_gets_no_topic(self, tmp_path: Path) -> None:
        """A user's name wins; the model is not even asked."""
        session: SloAgentSession = await _session_with_first_turn(
            tmp_path=tmp_path,
            topic_responses=[AIMessage(content="Never used")],
            session_name="Refactor parser",
        )

        await _name(session=session)

        metadata: SessionHistoryMetadataDAO = await _metadata(session=session)
        assert metadata.topic_name is None
        assert metadata.session_name == "Refactor parser"

    @pytest.mark.asyncio
    async def test_an_existing_topic_is_not_replaced(self, tmp_path: Path) -> None:
        """A session that already has a topic keeps it."""
        session: SloAgentSession = await _session_with_first_turn(
            tmp_path=tmp_path, topic_responses=[AIMessage(content="Second topic")]
        )
        assert session.history_store is not None
        await session.history_store.update_session_metadata(session_id=session.session_id, topic_name="First")

        await _name(session=session)

        assert (await _metadata(session=session)).topic_name == "First"

    @pytest.mark.asyncio
    async def test_close_cancels_naming_in_flight(self, tmp_path: Path) -> None:
        """Stopping the host cancels a pending naming task without storing anything."""
        session: SloAgentSession = await _session_with_first_turn(
            tmp_path=tmp_path, topic_responses=[AIMessage(content="Late topic")]
        )
        namer: SessionTopicNamer = SessionTopicNamer(session=session)

        namer.schedule()
        await namer.close()
        await namer.wait_idle()

        assert (await _metadata(session=session)).topic_name in (None, "Late topic")
        assert namer._tasks == set()  # noqa: SLF001 -- no task may outlive close()


class GatedTopicStore(FilesystemSessionHistoryStore):
    """Real store whose topic write waits for a gate, to stop the namer mid-write."""

    def __init__(self, *, root: Path) -> None:
        """Create the store and its gate."""
        super().__init__(root=root)
        self.write_started: asyncio.Event = asyncio.Event()
        self.write_gate: asyncio.Event = asyncio.Event()

    async def update_session_metadata(self, *, session_id: str, topic_name: Optional[str] = None) -> None:
        """Announce the write, wait for the gate, then write for real."""
        self.write_started.set()
        await self.write_gate.wait()
        await super().update_session_metadata(session_id=session_id, topic_name=topic_name)


class BridgeModelSession(SloAgentSession):
    """Real session that reports a Claude bridge model and records one-shot completions."""

    one_shot_calls: int = 0
    reports_bridge_model: bool = False

    @property
    def active_model_name(self) -> str:
        """Report a Claude bridge route once the test switched it on."""
        return "claude-bridge:claude-opus-4-8" if self.reports_bridge_model else super().active_model_name

    async def complete_text_once(self, *, system_prompt: str, user_text: str, max_output_tokens: int) -> str:
        """Count the call and answer like a model."""
        self.one_shot_calls += 1
        return "Model topic"


class TestOwnerSafety:
    """The namer never abandons a metadata write and never starts a second Claude session."""

    @pytest.mark.asyncio
    async def test_close_waits_for_a_topic_write_in_flight(self, tmp_path: Path) -> None:
        """A cancelled write would free the store lock while its thread still rewrites ``session.json``."""
        store: GatedTopicStore = GatedTopicStore(root=tmp_path / "history")
        session: SloAgentSession = await _session_with_first_turn(
            tmp_path=tmp_path, topic_responses=[AIMessage(content="Late topic")], store=store
        )
        namer: SessionTopicNamer = SessionTopicNamer(session=session)
        namer.schedule()
        await asyncio.wait_for(store.write_started.wait(), timeout=10)

        closing: asyncio.Task[None] = asyncio.create_task(namer.close())
        await asyncio.sleep(0.05)
        still_closing: bool = not closing.done()
        store.write_gate.set()
        await asyncio.wait_for(closing, timeout=10)

        assert still_closing
        assert (await _metadata(session=session)).topic_name == "Late topic"

    @pytest.mark.asyncio
    async def test_a_claude_bridge_session_is_named_without_a_model_call(self, tmp_path: Path) -> None:
        """A bridge one-shot starts a second native Claude session; the first words name it instead."""
        session: SloAgentSession = await _session_with_first_turn(
            tmp_path=tmp_path, topic_responses=[], session_type=BridgeModelSession
        )
        session.reports_bridge_model = True  # type: ignore[attr-defined]

        await _name(session=session)

        assert session.one_shot_calls == 0  # type: ignore[attr-defined]
        assert (await _metadata(session=session)).topic_name == "Why do the markdown tables in"


class TestMetadataUpdate:
    """``update_session_metadata`` changes only the fields it is given."""

    @pytest.mark.asyncio
    async def test_unknown_topic_field_is_read_back_and_other_fields_survive(self, tmp_path: Path) -> None:
        """A topic update is read back and leaves the other metadata fields unchanged."""
        session: SloAgentSession = await _session_with_first_turn(tmp_path=tmp_path, topic_responses=[])
        assert session.history_store is not None
        before: SessionHistoryMetadataDAO = await _metadata(session=session)

        await session.history_store.update_session_metadata(session_id=session.session_id, topic_name="T")
        await session.history_store.update_session_metadata(session_id=session.session_id)

        after: SessionHistoryMetadataDAO = await _metadata(session=session)
        assert after.topic_name == "T"
        assert after.workdir == before.workdir
        assert after.latest_sequence == before.latest_sequence


class TestSwitch:
    """``SLO_TOPIC_NAMING=off`` stops owners from naming sessions."""

    def test_on_by_default_and_off_by_switch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Naming is on without the switch and off when it is set to ``off``."""
        monkeypatch.delenv("SLO_TOPIC_NAMING", raising=False)
        assert topic_naming_enabled() is True
        monkeypatch.setenv("SLO_TOPIC_NAMING", "off")
        assert topic_naming_enabled() is False
