"""The sidebar's opening message: its event kind, projection, budget and one-time recording."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Optional

import pytest
from langchain_core.messages import BaseMessage, HumanMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.history.projector import SessionHistoryProjector
from src.agents.slo_agent.history.sidebar_context import (
    SIDEBAR_REQUEST_MAX_BYTES,
    SidebarContext,
    SidebarOpeningDAO,
)
from src.agents.slo_agent.history.transcript import ReplayEntryProjector
from src.agents.slo_agent.sessions.dao import SidebarRequestDAO
from src.agents.slo_agent.sessions.service import SloAgentSession


def _event(
    *,
    kind: HistoryEventKind,
    sequence: int,
    turn_id: Optional[str] = None,
    content: Optional[str] = None,
    metadata: Optional[dict] = None,
    event_id: Optional[str] = None,
) -> SessionHistoryEventDAO:
    return SessionHistoryEventDAO(
        event_id=event_id or str(uuid.uuid4()),
        session_id="s",
        turn_id=turn_id,
        sequence=sequence,
        kind=kind,
        payload=SessionHistoryEventPayloadDAO(content=content, metadata=metadata or {}),
    )


def _opening_event(*, sequence: int = 1) -> SessionHistoryEventDAO:
    return _event(
        kind="sidebar_opening",
        sequence=sequence,
        content="OPENING",
        metadata={"availability": "empty", "truncated": False},
    )


def _turn(*, turn_id: str, start: int, user: str, assistant: str) -> list[SessionHistoryEventDAO]:
    return [
        _event(kind="run_started", sequence=start, turn_id=turn_id),
        _event(kind="user_message", sequence=start + 1, turn_id=turn_id, content=user),
        _event(kind="assistant_message", sequence=start + 2, turn_id=turn_id, content=assistant),
        _event(kind="run_completed", sequence=start + 3, turn_id=turn_id),
    ]


def _contents(*, messages: list[BaseMessage]) -> list[str]:
    return [str(message.content) for message in messages]


class TestOpeningProjection:
    async def test_the_opening_is_the_first_human_message_of_every_replay(self) -> None:
        events = [
            _opening_event(sequence=1),
            *_turn(turn_id="t1", start=2, user="q1", assistant="a1"),
            # an unfinished turn is dropped from replay; the opening has no turn, so it survives
            _event(kind="user_message", sequence=6, turn_id="t2", content="lost"),
        ]

        messages = await SessionHistoryProjector.build_message_history(events=events)

        assert isinstance(messages[0], HumanMessage)
        assert _contents(messages=messages) == ["OPENING", "q1", "a1"]

    def test_the_opening_has_no_turn_id(self) -> None:
        assert _opening_event().turn_id is None

    def test_the_opening_gets_no_transcript_entry(self) -> None:
        events = [_opening_event(), *_turn(turn_id="t1", start=2, user="q1", assistant="a1")]

        entries = ReplayEntryProjector.build_entries(events=events)

        assert all("OPENING" not in str(entry) for entry in entries)
        assert ReplayEntryProjector.build_entries(events=[_opening_event()]) == []

    async def test_after_compaction_the_opening_is_covered_by_the_summary_and_not_replayed(self) -> None:
        kept_user = _event(kind="user_message", sequence=7, turn_id="t2", content="q2")
        events = [
            _opening_event(sequence=1),
            *_turn(turn_id="t1", start=2, user="q1", assistant="a1"),
            kept_user,
            _event(kind="assistant_message", sequence=8, turn_id="t2", content="a2"),
            _event(kind="run_completed", sequence=9, turn_id="t2"),
            _event(
                kind="compaction_summary",
                sequence=10,
                content="SUMMARY",
                metadata={"first_kept_entry_id": kept_user.event_id},
            ),
        ]

        messages = await SessionHistoryProjector.build_message_history(events=events)

        contents = _contents(messages=messages)
        assert "SUMMARY" in contents[0] and contents[1:] == ["q2", "a2"]
        assert not any("OPENING" in text for text in contents)


class TestOpeningIsIgnoredWhenReadingAParent:
    async def test_a_parent_opening_never_becomes_a_copied_exchange(self, tmp_path: Path) -> None:
        store = FilesystemSessionHistoryStore(root=tmp_path / "history")
        await store.ensure_session(session_id="parent", workdir=tmp_path, model_name="m")
        await store.append_event(event=_opening_event().model_copy(update={"session_id": "parent"}))
        for event in _turn(turn_id="t1", start=2, user="what is X", assistant="X is Y"):
            await store.append_event(event=event.model_copy(update={"session_id": "parent"}))

        opening = await SidebarContext(history_store=store).build_opening(
            parent_session_id="parent", sidebar_request=SidebarRequestDAO(sidebar_subject="s")
        )

        assert "what is X" in opening.text
        assert "OPENING" not in opening.text


class TestBuildOpening:
    @staticmethod
    async def _parent_store(
        *, tmp_path: Path, exchanges: list[tuple[str, str]]
    ) -> FilesystemSessionHistoryStore:
        store = FilesystemSessionHistoryStore(root=tmp_path / "history")
        await store.ensure_session(session_id="parent", workdir=tmp_path, model_name="m")
        for index, (user, assistant) in enumerate(exchanges):
            for event in _turn(turn_id=f"t{index}", start=index * 4 + 1, user=user, assistant=assistant):
                await store.append_event(event=event.model_copy(update={"session_id": "parent"}))
        return store

    async def test_text_carries_template_subject_excerpt_and_exchanges(self, tmp_path: Path) -> None:
        store = await self._parent_store(tmp_path=tmp_path, exchanges=[("where is it", "in main.py")])
        request = SidebarRequestDAO(sidebar_subject="Why slow?", excerpt="a quoted line")

        opening = await SidebarContext(history_store=store).build_opening(
            parent_session_id="parent", sidebar_request=request
        )

        assert opening.availability == "available" and not opening.truncated
        assert opening.text.startswith("This is a sidebar discussion.")
        assert "Subject: Why slow?" in opening.text
        assert "Quoted text: a quoted line" in opening.text
        assert '{"user":"where is it","assistant":"in main.py"}' in opening.text

    async def test_text_stays_within_the_budget_and_keeps_the_newest_exchanges(self, tmp_path: Path) -> None:
        exchanges = [(f"question {i}", f"answer {i} " + "é" * 3000) for i in range(30)]
        store = await self._parent_store(tmp_path=tmp_path, exchanges=exchanges)
        request = SidebarRequestDAO(sidebar_subject="s", excerpt="x" * 8000)

        opening = await SidebarContext(history_store=store).build_opening(
            parent_session_id="parent", sidebar_request=request
        )

        assert len(opening.text.encode("utf-8")) <= SIDEBAR_REQUEST_MAX_BYTES
        assert opening.truncated
        assert "question 29" in opening.text
        assert "question 0" not in opening.text

    async def test_a_parent_without_exchanges_is_reported_empty(self, tmp_path: Path) -> None:
        store = await self._parent_store(tmp_path=tmp_path, exchanges=[])

        opening = await SidebarContext(history_store=store).build_opening(
            parent_session_id="parent", sidebar_request=SidebarRequestDAO(sidebar_subject="s")
        )

        assert opening.availability == "empty"

    async def test_an_unreadable_parent_still_yields_an_opening(self, tmp_path: Path) -> None:
        store = FilesystemSessionHistoryStore(root=tmp_path / "history")

        opening = await SidebarContext(history_store=store).build_opening(
            parent_session_id="missing", sidebar_request=SidebarRequestDAO(sidebar_subject="Why?")
        )

        assert opening.availability == "unavailable"
        assert "Subject: Why?" in opening.text
        assert "could not be read" in opening.text


class TestRecordSidebarOpening:
    @staticmethod
    def _session(*, tmp_path: Path) -> SloAgentSession:
        return SloAgentSession(
            agent=SloAgent(llm=FauxChatModel(responses=[]), cwd=str(tmp_path), tools=[]),
            workdir=tmp_path,
            session_id=str(uuid.uuid4()),
            history_store=FilesystemSessionHistoryStore(root=tmp_path / "history"),
            enable_history=True,
        )

    async def test_the_opening_is_appended_once_and_a_second_call_raises(self, tmp_path: Path) -> None:
        session = self._session(tmp_path=tmp_path)
        opening = SidebarOpeningDAO(text="OPENING", availability="empty", truncated=False)

        await session.record_sidebar_opening(opening=opening)
        with pytest.raises(RuntimeError):
            await session.record_sidebar_opening(opening=opening)

        assert session.history_store is not None
        events = await session.history_store.load_events(session_id=session.session_id)
        recorded = [event for event in events if event.kind == "sidebar_opening"]
        assert len(recorded) == 1
        assert recorded[0].turn_id is None and recorded[0].payload.content == "OPENING"
        assert recorded[0].payload.metadata == {"availability": "empty", "truncated": False}

    async def test_a_resumed_session_with_an_opening_in_history_refuses_a_second(
        self, tmp_path: Path
    ) -> None:
        first = self._session(tmp_path=tmp_path)
        opening = SidebarOpeningDAO(text="OPENING", availability="empty", truncated=False)
        await first.record_sidebar_opening(opening=opening)
        resumed = SloAgentSession(
            agent=SloAgent(llm=FauxChatModel(responses=[]), cwd=str(tmp_path), tools=[]),
            workdir=tmp_path,
            session_id=first.session_id,
            history_store=FilesystemSessionHistoryStore(root=tmp_path / "history"),
            enable_history=True,
        )

        with pytest.raises(RuntimeError):
            await resumed.record_sidebar_opening(opening=opening)
