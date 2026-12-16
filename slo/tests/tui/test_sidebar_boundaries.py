"""Boundary journeys for ``/sidebar`` (118.a.2 §7 A8, A9, A10).

Real channels SQLite, real filesystem history store under ``tmp_path`` and the real slash
router. Only the model provider is faked, by the existing journey helpers.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import BinaryIO, Optional

import pytest
from langchain_core.messages import AIMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.agents.slo_agent.history.sidebar_context import SidebarContext, SidebarContextDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.dao import SIDEBAR_USAGE, SidebarRequestDAO
from src.channels.dao import ChannelMessageDAO
from src.desktop.commands.catalog import DesktopSlashCommandCatalog
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.tui.slash_router import SlashCommandResultDAO, SlashRouter
from tests.agents.slo_agent.channel_delivery.test_command_runner import Journey, _start_journey

TUI_ONLY_REPLY: str = "This command is available only in the terminal UI."

# request.md lines 192-201: the operator's real paste, including its trailing spaces.
REQUEST_PASTE: str = (
    "/sidebar \n\n> \n> # · Option\n"
    "> 1 · Change the spec: remove Monaco's TypeScript providers and register them again (recommended)\n"
    "> 2 · Drop that requirement (A15)\n> 3 · Leave 07.a.4 blocked\n> \n> \nWhat are the options for? "
)
REQUEST_EXCERPT: str = (
    "# · Option\n"
    "1 · Change the spec: remove Monaco's TypeScript providers and register them again (recommended)\n"
    "2 · Drop that requirement (A15)\n3 · Leave 07.a.4 blocked"
)


def _router_session(*, tmp_path: Path) -> SloAgentSession:
    """Build a real history-enabled session the router may inspect; its model is never called."""
    return SloAgentSession(
        agent=SloAgent(
            llm=FauxChatModel(responses=[AIMessage(content="unused")]), cwd=str(tmp_path), tools=[]
        ),
        workdir=tmp_path,
        session_id="0d6c3b2a-5f4e-4a1b-9c8d-7e6f5a4b3c2d",
        history_store=FilesystemSessionHistoryStore(root=tmp_path / "history"),
        enable_history=True,
    )


async def test_sidebar_is_local_to_textual(tmp_path: Path) -> None:
    """A8: Desktop omits /sidebar; a channel row is refused before anything is recorded."""
    names: list[str] = [command.name for command in DesktopSlashCommandCatalog().list_commands().commands]
    assert "sidebar" not in names
    assert "help" in names
    journey: Journey = await _start_journey(tmp_path=tmp_path, session_type=SloAgentSession)
    try:
        request: ChannelMessageDAO = await journey.send(text="/sidebar What are the options for?")
        reply: ChannelMessageDAO = await journey.reply_to(request=request)
        events: list[SessionHistoryEventDAO] = await journey.command_events()
        assert reply.message_contents == TUI_ONLY_REPLY
        assert events == []
        assert journey.runner.ran == []
    finally:
        await journey.stop()


# (line, expected subject, expected excerpt); a ``None`` subject means the usage refusal.
GRAMMAR_CASES: list[tuple[str, Optional[str], Optional[str]]] = [
    ("/sidebar Why?", "Why?", None),
    ("/sidebar\nWhy?", "Why?", None),
    ("/sidebar   a\n  b  ", "a b", None),
    ("/sidebar Q\r\n> quote\r\n", "Q", "quote"),
    ("/sidebar Q\r>   three", "Q", "  three"),
    ("/sidebar Q\n   > indented", "Q", "indented"),
    ("/sidebar Q\n    > four spaces", "Q > four spaces", None),
    ("/sidebar Q\n> a\tb", "Q", "a\tb"),
    ("/sidebar Q" + "\n" * 16_382 + "R", "Q R", None),
    ("/sidebar", None, None),
    ("/sidebar   ", None, None),
    ("/sidebar\tWhy?", None, None),
    ("/sidebar\u00a0Why?", None, None),
    ("/sidebar \x0cWhy?", None, None),
    ("/sidebar Why?\x07", None, None),
    ("/sidebar Why?\x7f", None, None),
    ("/sidebar > only a quote", None, None),
    ("/sidebar Q\n> a\nmiddle\n> b", None, None),
    ("/sidebar Q" + "\n" * 16_383 + "R", None, None),
    ("/sidebar " + "a" * 513, None, None),
    ("/sidebar Q\n> " + "b" * 8_193, None, None),
]


@pytest.mark.parametrize(
    ("line", "subject", "excerpt"), GRAMMAR_CASES, ids=[f"case{i}" for i in range(len(GRAMMAR_CASES))]
)
async def test_sidebar_request_validation(
    tmp_path: Path, line: str, subject: Optional[str], excerpt: Optional[str]
) -> None:
    """A9: the router and ``SidebarRequestDAO.parse`` agree on every grammar case."""
    result: SlashCommandResultDAO = await SlashRouter.dispatch(
        line=line, session=_router_session(tmp_path=tmp_path)
    )
    if subject is None:
        assert result.sidebar_request is None
        assert result.rendered == SIDEBAR_USAGE
        with pytest.raises(ValueError):
            SidebarRequestDAO.parse(arguments=line.removeprefix("/sidebar").lstrip(" \n"))
        return
    assert result.sidebar_request == SidebarRequestDAO(sidebar_subject=subject, excerpt=excerpt)
    assert (
        SidebarRequestDAO.parse(arguments=line.removeprefix("/sidebar").lstrip(" \r\n"))
        == result.sidebar_request
    )


async def test_sidebar_request_validation_of_the_request_paste(tmp_path: Path) -> None:
    """A9: the operator's real paste parses into its subject and excerpt; the token is case-sensitive."""
    session: SloAgentSession = _router_session(tmp_path=tmp_path)
    result: SlashCommandResultDAO = await SlashRouter.dispatch(line=REQUEST_PASTE, session=session)
    expected: SidebarRequestDAO = SidebarRequestDAO(
        sidebar_subject="What are the options for?", excerpt=REQUEST_EXCERPT
    )
    assert result.sidebar_request == expected
    assert SidebarRequestDAO.parse(arguments=REQUEST_PASTE.removeprefix("/sidebar ")) == expected
    upper: SlashCommandResultDAO = await SlashRouter.dispatch(line="/SIDEBAR Why?", session=session)
    assert upper.sidebar_request is None
    assert upper.rendered == "unknown command: /SIDEBAR"


PRIMARY_ID: str = "5b1f0c9e-2d3a-4c6b-8e7f-9a0b1c2d3e4f"
SIDEBAR_ID: str = "8c2e1d0f-3b4a-4d5c-9f6e-0a1b2c3d4e5f"
NEWEST_ANSWER: str = "\u00e9" * 20_000 + chr(0x1F642) * 10_000


async def _seed_pair(*, store: FilesystemSessionHistoryStore, turn_id: str, user: str, answer: str) -> None:
    """Append one completed primary turn: the user text, the final answer and ``run_completed``."""
    turn: tuple[tuple[HistoryEventKind, Optional[str]], ...] = (
        ("user_message", user),
        ("assistant_message", answer),
        ("run_completed", None),
    )
    for kind, content in turn:
        await store.append_event(
            event=SessionHistoryEventDAO(
                event_id=f"{turn_id}-{kind}",
                session_id=PRIMARY_ID,
                turn_id=turn_id,
                sequence=0,
                kind=kind,
                payload=SessionHistoryEventPayloadDAO(content=content),
            )
        )


async def _clipping_store(*, tmp_path: Path) -> FilesystemSessionHistoryStore:
    """Build the A9 clipping fixture: one older pair, then the oversized newest pair, no summary."""
    store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path / "history")
    await store.ensure_session(session_id=PRIMARY_ID, workdir=tmp_path, model_name="faux")
    await _seed_pair(store=store, turn_id="older", user="older question", answer="older answer")
    await _seed_pair(store=store, turn_id="newest", user="u" * 4_096, answer=NEWEST_ANSWER)
    return store


# (excerpt, envelope E, allowance A, kept user, head, tail, omitted, final bytes): 118.a.2 section 7.
CLIPPING_ROWS: list[tuple[Optional[str], int, int, int, int, int, int, int]] = [
    (None, 99, 12_288, 1_536, 3_564, 7_128, 69_308, 12_386),
    ('"' * 8_192, 16_481, 8_095, 1_011, 2_340, 4_684, 72_976, 24_575),
]


def _utf8(text: str) -> int:
    """Return a string's UTF-8 byte count."""
    return len(text.encode("utf-8"))


@pytest.mark.parametrize(
    ("excerpt", "envelope", "allowance", "user", "head", "tail", "omitted", "final"),
    CLIPPING_ROWS,
    ids=["plain", "quotes"],
)
async def test_sidebar_context_budget_and_generation(
    tmp_path: Path,
    excerpt: Optional[str],
    envelope: int,
    allowance: int,
    user: int,
    head: int,
    tail: int,
    omitted: int,
    final: int,
) -> None:
    """A9: the newest pair is clipped to exact bytes on character boundaries; the older pair is excluded."""
    store: FilesystemSessionHistoryStore = await _clipping_store(tmp_path=tmp_path)
    request: SidebarRequestDAO = SidebarRequestDAO(sidebar_subject="Test", excerpt=excerpt)
    empty: dict[str, object] = {
        "sidebar_subject": "Test",
        "excerpt": excerpt,
        "question": None,
        "sidebar_history": [],
        "primary_context": [],
    }
    assert _utf8(json.dumps(empty, ensure_ascii=False, separators=(",", ":"))) == envelope
    sidebar_context: SidebarContext = SidebarContext(history_store=store)
    fork: SidebarContextDAO = await sidebar_context.capture(
        parent_session_id=PRIMARY_ID, sidebar_request=request
    )
    items: list[dict[str, str]] = json.loads(fork.text)
    assert (fork.availability, fork.truncated, len(items)) == ("available", True, 1)
    assert "older" not in fork.text
    assert _utf8(json.dumps(items[0], ensure_ascii=False, separators=(",", ":"))) + 1 == allowance
    kept_head, kept_tail = items[0]["assistant"].split(f"\n[\u2026 {omitted} bytes omitted \u2026]\n")
    assert items[0]["user"] == "u" * user
    assert kept_head == "\u00e9" * (head // 2)
    assert kept_tail == chr(0x1F642) * (tail // 4)
    prompt: str = await sidebar_context.build_prompt(
        session_id=SIDEBAR_ID, sidebar_request=request, sidebar_context=fork, question=None
    )
    assert _utf8(prompt) == final
    assert json.loads(prompt)["primary_context"] == items
    assert "\ufffd" not in prompt


async def _generation_copies(*, tmp_path: Path, count: int) -> list[Path]:
    """Write ``count`` copies of a second primary log generation that holds one new completed pair."""
    other: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path / "next")
    await other.ensure_session(session_id=PRIMARY_ID, workdir=tmp_path, model_name="faux")
    await _seed_pair(store=other, turn_id="rotated", user="rotated question", answer="rotated answer")
    source: Path = tmp_path / "next" / PRIMARY_ID / "events.jsonl"
    copies: list[Path] = [tmp_path / f"generation-{index}.jsonl" for index in range(count)]
    for copy in copies:
        copy.write_bytes(source.read_bytes())
    return copies


def _rotating_store(
    *, root: Path, generations: list[Path], reads: list[int]
) -> FilesystemSessionHistoryStore:
    """Real store that replaces the primary log after each read, before the generation check."""
    target: Path = root / PRIMARY_ID / "events.jsonl"

    class _RotatingStore(FilesystemSessionHistoryStore):
        @classmethod
        def _read_observation_bytes(
            cls, *, stream: BinaryIO, max_bytes: int
        ) -> tuple[bytes, str, bool, bool]:
            observed: tuple[bytes, str, bool, bool] = super()._read_observation_bytes(
                stream=stream, max_bytes=max_bytes
            )
            reads.append(len(observed[0]))
            if generations:
                os.replace(generations.pop(0), target)
            return observed

    return _RotatingStore(root=root)


@pytest.mark.parametrize(
    ("rotations", "availability"), [(1, "available"), (2, "unavailable")], ids=["once", "twice"]
)
async def test_sidebar_context_retries_one_changed_generation(
    tmp_path: Path, rotations: int, availability: str
) -> None:
    """A10: a log replaced during capture is read again once; a second change yields an empty fork."""
    seeded: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path / "history")
    await seeded.ensure_session(session_id=PRIMARY_ID, workdir=tmp_path, model_name="faux")
    await _seed_pair(store=seeded, turn_id="first", user="first question", answer="first answer")
    reads: list[int] = []
    generations: list[Path] = await _generation_copies(tmp_path=tmp_path, count=rotations)
    store: FilesystemSessionHistoryStore = _rotating_store(
        root=tmp_path / "history", generations=generations, reads=reads
    )
    request: SidebarRequestDAO = SidebarRequestDAO(sidebar_subject="Test")
    fork: SidebarContextDAO = await SidebarContext(history_store=store).capture(
        parent_session_id=PRIMARY_ID, sidebar_request=request
    )
    assert len(reads) == 2
    assert fork.availability == availability
    assert "first" not in fork.text
    if availability == "available":
        assert json.loads(fork.text) == [{"user": "rotated question", "assistant": "rotated answer"}]
    else:
        assert (fork.text, fork.truncated) == ("[]", False)
