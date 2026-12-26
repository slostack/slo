"""Spec 118.a.2 acceptance: a sidebar discussion beside a running primary session.

Every journey drives the real ``SloTUI`` with Pilot, the real shared progress modal, a
real ``SloAgentSession`` and real JSONL history under ``tmp_path``. Only the model
provider is doubled (``FauxChatModel`` / ``GatedFauxChatModel``, patched where the
provider client is built). State is observed (history files, screen stack, painted
rows), never slept for.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, Static

from src.agents.base import LLMBuildResult
from langchain_core.messages import AIMessage
from pydantic import Field

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO, SessionHistoryEventPayloadDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_resolver import CredentialResolver
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.tui.app import SloTUI
from src.tui.components.prompt_input.component import PromptInputComponent
from src.tui.sidebar.errors import SIDEBAR_NOTICES
from src.tui.widgets.sub_agent_fleet_panel import SubAgentFleetPanel
from src.tui.workflows.dao import WorkflowSessionRowDAO
from src.tui.workflows.session_progress_screen import SessionProgressScreen
from tests.conftest import GatedFauxChatModel
from tests.tui.authentication._painted_output import wait_for_condition
from tests.tui.test_code_command import transcript_lines
from tests.tui.test_slash_admission_mounted import HeldPreparationSession

PRIMARY_ID: str = "5f0c6a52-3d1e-4a57-9a3c-0d4f6e8b1c27"
SUBJECT: str = "What are the options for?"
_PRIMARY_MODEL: str = "gpt-5.4"


def answer(*, content: str) -> FauxChatModel:
    """Return a provider that answers once with ``content``."""
    return FauxChatModel(responses=[FauxChatModel.assistant_message(content=content)])


def gated(*, content: str, release: asyncio.Event, contents: Sequence[str] = ()) -> GatedFauxChatModel:
    """Return a provider whose first call waits on ``release`` and that records every call."""
    return GatedFauxChatModel(
        responses=[FauxChatModel.assistant_message(content=text) for text in (content, *contents)],
        first_call_release=release,
    )


class ToolRecordingFauxChatModel(GatedFauxChatModel):
    """Gated provider double that records the tools each provider request carried."""

    call_tools: list[list[object]] = Field(
        default_factory=list, description="Tools bound or passed per provider call, shared across clones."
    )

    def __init__(
        self,
        *,
        responses: Sequence[AIMessage],
        first_call_release: asyncio.Event,
        provider_calls: Optional[list[list[str]]] = None,
    ) -> None:
        """Script responses and the first-call hold exactly as the gated double does."""
        super().__init__(
            responses=responses, first_call_release=first_call_release, provider_calls=provider_calls
        )

    def bind_tools(self, tools: Sequence[object], *, tool_choice: Optional[str] = None, **kwargs: object) -> "ToolRecordingFauxChatModel":  # type: ignore[override]
        """Return a recording clone that carries ``tools`` and shares every log."""
        clone: ToolRecordingFauxChatModel = ToolRecordingFauxChatModel(
            responses=list(self.queue),
            first_call_release=self.first_call_release,
            provider_calls=self.provider_calls,
        )
        clone.bound_tools = list(tools)  # type: ignore[arg-type]
        clone.provider_calls = self.provider_calls
        clone.call_tools = self.call_tools
        clone._first_call_gate_consumed = self._first_call_gate_consumed
        return clone

    async def _astream(self, messages: list, stop: Optional[list[str]] = None, run_manager: object = None, **kwargs: object):  # type: ignore[no-untyped-def, override]
        """Record bound and per-call tools, then stream as the gated double does."""
        self.call_tools.append([*self.bound_tools, *(kwargs.get("tools") or [])])  # type: ignore[misc]
        async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):  # type: ignore[arg-type]
            yield chunk


class GatedSummaryModel(FauxChatModel):
    """Provider double whose non-streaming call (the compaction summarizer) waits on an event."""

    summary_started: asyncio.Event = Field(description="Set when the summarizer call reaches the provider.")
    summary_release: asyncio.Event = Field(description="The summarizer call waits until this is set.")

    def __init__(
        self, *, summary: str, summary_started: asyncio.Event, summary_release: asyncio.Event
    ) -> None:
        """Script one summary response and the two events that observe and hold it."""
        super().__init__(
            responses=[FauxChatModel.assistant_message(content=summary)],
            summary_started=summary_started,
            summary_release=summary_release,
        )

    def bind_tools(self, tools: Sequence[object], *, tool_choice: Optional[str] = None, **kwargs: object) -> "GatedSummaryModel":  # type: ignore[override]
        """Return a clone that keeps the same hold."""
        clone: GatedSummaryModel = GatedSummaryModel(
            summary="unused", summary_started=self.summary_started, summary_release=self.summary_release
        )
        clone.queue = self.queue.__class__(self.queue)
        return clone

    async def _agenerate(self, messages: list, stop: Optional[list[str]] = None, run_manager: object = None, **kwargs: object):  # type: ignore[no-untyped-def, override]
        """Hold the summarizer call until released."""
        self.summary_started.set()
        await self.summary_release.wait()
        return await super()._agenerate(messages=messages, stop=stop, run_manager=run_manager, **kwargs)  # type: ignore[arg-type]


@dataclass
class SidebarWorld:
    """One running TUI over a real primary session and real history."""

    app: SloTUI
    pilot: Pilot
    session: SloAgentSession
    history_root: Path

    def sidebar_ids(self) -> list[str]:
        """Return the ids of every history folder that is not the primary."""
        if not self.history_root.exists():
            return []
        return sorted(
            path.name for path in self.history_root.iterdir() if path.name != self.session.session_id
        )

    def sidebar_record(self, *, sidebar_id: str) -> dict[str, object]:
        """Read one sidebar's ``session.json``."""
        return json.loads((self.history_root / sidebar_id / "session.json").read_text(encoding="utf-8"))

    def sidebar_events(self, *, sidebar_id: str) -> list[dict[str, object]]:
        """Read one sidebar's ``events.jsonl``."""
        path: Path = self.history_root / sidebar_id / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def progress_screen(self) -> Optional[SessionProgressScreen]:
        """Return the shared progress modal when it is the active screen."""
        screen = self.app.screen
        return screen if isinstance(screen, SessionProgressScreen) else None

    def notices(self) -> list[str]:
        """Return the visible toast notices."""
        return [str(notification.message) for notification in self.app._notifications]

    def completed_runs(self, *, session_id: str) -> int:
        """Count ``run_completed`` events in one session's history."""
        return sum(
            1 for event in self.sidebar_events(sidebar_id=session_id) if event.get("kind") == "run_completed"
        )

    def draft(self) -> str:
        """Return the primary prompt editor's text."""
        return self.app.query_one(PromptInputComponent).text

    async def submit(self, *, line: str) -> None:
        """Type ``line`` in the primary prompt and press Enter."""
        self.app.query_one(PromptInputComponent).text = line
        self.app.query_one(PromptInputComponent).focus()
        await self.pilot.press("enter")

    async def wait(self, *, description: str, predicate: Callable[[], bool]) -> None:
        """Poll an observable condition."""
        await wait_for_condition(pilot=self.pilot, predicate=predicate, description=description)


def _credential() -> CredentialDAO:
    """Return a fake provider credential that never leaves the process."""
    return CredentialDAO(
        provider=ProviderName.OPENAI, auth_type=AuthType.API_KEY, access_token="sidebar-test-key"
    )


@asynccontextmanager
async def sidebar_world(
    *,
    tmp_path: Path,
    models: Sequence[FauxChatModel],
    session_id: str = PRIMARY_ID,
    size: tuple[int, int] = (120, 40),
    channel_gateway: Optional[ChannelGateway] = None,
    session: Optional[SloAgentSession] = None,
) -> AsyncIterator[SidebarWorld]:
    """Run the real TUI; provider clients are handed out from ``models`` in build order."""
    history_root: Path = tmp_path / "history"
    primary: SloAgentSession = session or SloAgentSession.build(
        config=SessionConfigDAO(
            workdir=tmp_path,
            model_name=_PRIMARY_MODEL,
            enable_history=True,
            history_root=history_root,
            session_id=session_id,
        )
    )
    queue: list[FauxChatModel] = list(models)

    def build_client(**_kwargs: object) -> LLMBuildResult:
        return LLMBuildResult(llm=queue.pop(0), supports_explicit_caching=False)

    gateway: ChannelGateway
    if channel_gateway is None:
        repository: ChannelRepository = ChannelRepository(db_path=tmp_path / "channels.db")
        await repository.open()
        gateway = ChannelGateway(repository=repository)
    else:
        gateway = channel_gateway
    with (
        CredentialResolver.bind_build_credential(credential=_credential()),
        patch("src.agents.slo_agent.graph.LLMFactory.create", side_effect=build_client),
    ):
        app: SloTUI = SloTUI(session=primary, channel_gateway=gateway)
        async with app.run_test(size=size) as pilot:
            world: SidebarWorld = SidebarWorld(
                app=app, pilot=pilot, session=primary, history_root=history_root
            )
            await world.wait(description="sidebar owner bound", predicate=lambda: app._sidebar is not None)
            yield world


def _text(*, screen: SessionProgressScreen, selector: str) -> str:
    """Return one painted ``Static``'s literal text."""
    return str(screen.query_one(selector, Static).render())


# ---------------------------------------------------------------------------
# A2
# ---------------------------------------------------------------------------

_INVALID_DRAFTS: list[str] = [
    "/sidebar",
    "/sidebar\tWhat are the options for?",
    "/sidebar " + "x" * 16_400,
    "/sidebar " + "y" * 600,
    "/sidebar\t./src/tui/app.py",
]


@pytest.mark.parametrize(
    "draft",
    _INVALID_DRAFTS,
    ids=["empty", "tab-separator", "oversized-body", "oversized-subject", "path-after-tab"],
)
async def test_sidebar_rejects_invalid_drafts_and_disables_path_suggestions(
    tmp_path: Path, draft: str
) -> None:
    """A refused draft stays in the editor and creates no history, model call or queue row."""
    model: FauxChatModel = answer(content="never asked")
    async with sidebar_world(tmp_path=tmp_path, models=[model]) as world:
        await world.submit(line=draft)
        await world.wait(
            description="refusal notice",
            predicate=lambda: any("sidebar" in notice.lower() for notice in world.notices()),
        )
        assert not any("/sidebar" in text for text, _ in transcript_lines(app=world.app))
        assert world.draft().strip() == draft.strip()
        assert world.progress_screen() is None
        assert world.sidebar_ids() == []
        assert len(model.queue) == 1
        poller = world.session.channel_poller
        assert poller is None or await poller.pending_prompts() == []
        assert not world.app.query_one(PromptInputComponent)._slash_suggestion_state.visible


async def test_sidebar_launch_while_not_ready_keeps_draft_and_starts_nothing(tmp_path: Path) -> None:
    """A session still preparing its model refuses ``/sidebar`` and keeps the draft."""
    session: HeldPreparationSession = HeldPreparationSession(workdir=tmp_path, pending=True)
    async with sidebar_world(tmp_path=tmp_path, models=[], session=session) as world:
        await world.submit(line=f"/sidebar {SUBJECT}")
        await world.wait(
            description="preparation notice",
            predicate=lambda: any(
                text == "Model preparation required." for text, _ in transcript_lines(app=world.app)
            ),
        )
        assert world.draft().strip() == f"/sidebar {SUBJECT}"
        assert world.progress_screen() is None
        assert world.sidebar_ids() == []


# ---------------------------------------------------------------------------
# A3
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [(120, 40), (60, 20)], ids=["wide", "narrow"])
async def test_sidebar_uses_shared_progress_screen(tmp_path: Path, size: tuple[int, int]) -> None:
    """The modal opens before the provider answers, with sidebar controls and no workflow controls."""
    release: asyncio.Event = asyncio.Event()
    provider: GatedFauxChatModel = gated(content="Three options.", release=release)
    async with sidebar_world(tmp_path=tmp_path, models=[provider], size=size) as world:
        try:
            await world.submit(line=f"/sidebar {SUBJECT}")
            await world.wait(
                description="sidebar modal", predicate=lambda: world.progress_screen() is not None
            )
            screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
            assert screen.key.source == "sidebar"
            assert screen.key.orchestrator_session_id == PRIMARY_ID
            assert world.draft() == ""
            await world.wait(
                description="provider reached while gated",
                predicate=lambda: len(provider.provider_calls) == 1,
            )
            assert (
                _text(screen=screen, selector="#progress-heading") == f"Session ID · {screen.key.session_id}"
            )
            assert _text(screen=screen, selector="#progress-model") == f"Model · {_PRIMARY_MODEL}"
            assert _text(screen=screen, selector="#progress-parent-session-id") == (
                f"Parent Session ID · {PRIMARY_ID}"
            )
            assert _text(screen=screen, selector="#sidebar-subject") == "Sidebar Subject"
            assert _text(screen=screen, selector="#task-description") == SUBJECT
            assert [str(button.label) for button in screen.query(Button)] == ["End sidebar", "Send to parent"]
            assert not screen.query("#minimize") and not screen.query("#abort-child")
            assert screen.query("#sidebar-editor")
            panel: SubAgentFleetPanel = world.app.query_one(SubAgentFleetPanel)
            assert [item.row.key for item in panel._rows] == [screen.key]
            editor = screen.query_one("#sidebar-editor")
            editor.load_text("draft words")  # type: ignore[attr-defined]
            editor.focus()
            for expected in (True, False):
                await world.pilot.press("ctrl+f")
                await world.pilot.pause()
                region = screen.query_one("#progress-box").region
                assert ((region.width, region.height) == size) is expected
                assert screen.focused is editor and editor.text == "draft words"  # type: ignore[attr-defined]
        finally:
            release.set()
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A12, A14
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "primary_id", ["Primary.Session_42", PRIMARY_ID.upper()], ids=["custom-id", "uppercase-uuid"]
)
async def test_sidebar_rejects_noncanonical_parent_id(tmp_path: Path, primary_id: str) -> None:
    """A primary without a canonical UUID id gets the fixed notice: no modal and no files."""
    model: FauxChatModel = answer(content="never asked")
    session: SloAgentSession = SloAgentSession.build(
        config=SessionConfigDAO(
            workdir=tmp_path,
            model_name=_PRIMARY_MODEL,
            enable_history=True,
            history_root=tmp_path / "history",
            session_id=primary_id,
        )
    )
    async with sidebar_world(tmp_path=tmp_path, models=[model], session=session) as world:
        await world.submit(line=f"/sidebar {SUBJECT}")
        await world.wait(
            description="canonical-id notice",
            predicate=lambda: SIDEBAR_NOTICES["parent_not_canonical"] in world.notices(),
        )
        assert world.progress_screen() is None
        assert world.draft().strip() == f"/sidebar {SUBJECT}"
        assert world.sidebar_ids() == []
        assert len(model.queue) == 1


# ---------------------------------------------------------------------------
# A4
# ---------------------------------------------------------------------------

_REQUEST_LIMIT_BYTES: int = 24_576


@pytest.mark.parametrize("model_name", ["gpt-5.4", "claude-opus-4-8"], ids=["direct-openai", "claude-direct"])
async def test_sidebar_pins_route_and_bounds_provider_requests(tmp_path: Path, model_name: str) -> None:
    """The sidebar keeps the primary's route and reasoning, has tools, and sends its bounded opening once."""
    primary_release: asyncio.Event = asyncio.Event()
    primary_release.set()
    primary: GatedFauxChatModel = gated(
        content="a" * 30_000, release=primary_release, contents=["b" * 30_000, "c" * 30_000]
    )
    sidebar_release: asyncio.Event = asyncio.Event()
    sidebar_release.set()
    sidebar: ToolRecordingFauxChatModel = ToolRecordingFauxChatModel(
        responses=[
            FauxChatModel.assistant_message(content=text) for text in ("First sidebar answer.", "Second.")
        ],
        first_call_release=sidebar_release,
    )
    session: SloAgentSession = SloAgentSession.build(
        config=SessionConfigDAO(
            workdir=tmp_path,
            model_name=model_name,
            enable_history=True,
            history_root=tmp_path / "history",
            session_id=PRIMARY_ID,
        )
    )
    async with sidebar_world(tmp_path=tmp_path, models=[primary, sidebar], session=session) as world:
        for index in range(3):
            await world.submit(line=f"primary question {index} " + "u" * 4_000)
            await world.wait(
                description=f"primary turn {index + 1} completed",
                predicate=partial(
                    lambda expected: world.completed_runs(session_id=PRIMARY_ID) == expected, index + 1
                ),
            )
        excerpt: str = "q" * 8_000
        await world.submit(line=f"/sidebar {SUBJECT}\n> {excerpt}")
        await world.wait(description="first answer stored", predicate=lambda: len(world.sidebar_ids()) == 1)
        (sidebar_id,) = world.sidebar_ids()
        await world.wait(
            description="first sidebar turn completed",
            predicate=lambda: world.completed_runs(session_id=sidebar_id) == 1,
        )
        screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
        editor = screen.query_one("#sidebar-editor")
        editor.load_text("Which one first?")  # type: ignore[attr-defined]
        editor.focus()
        await world.pilot.press("enter")
        await world.wait(
            description="second sidebar turn completed",
            predicate=lambda: world.completed_runs(session_id=sidebar_id) == 2,
        )
        record = world.sidebar_record(sidebar_id=sidebar_id)
        assert record["model_name"] == model_name
        assert record["parent_session_id"] == PRIMARY_ID
        assert record["session_role"] == "sub_agent"
        assert record["sidebar"]["reasoning_level"] == session.active_reasoning_level  # type: ignore[index]
        assert len(sidebar.provider_calls) == 2, "one provider call per turn: no summarizer, no continuation"
        assert all(sidebar.call_tools), "every sidebar provider request carries the session's tools"
        for call in sidebar.provider_calls:
            system, opening = call[0], call[1]
            assert "sidebar" not in system.lower().split("\n", 1)[0]
            assert opening.startswith("This is a sidebar discussion.")
            assert len(opening.encode("utf-8")) <= _REQUEST_LIMIT_BYTES
            assert f"Subject: {SUBJECT}" in opening
        first, second = sidebar.provider_calls
        assert first[1:] == second[1:3], "the opening and the subject are replayed unchanged"
        assert first[2] == SUBJECT
        assert second[-1] == "Which one first?"
        assert len([text for text in second if text.startswith("This is a sidebar discussion.")]) == 1
        assert world.completed_runs(session_id=PRIMARY_ID) == 3
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A5
# ---------------------------------------------------------------------------

_TERMINAL_KINDS: frozenset[str] = frozenset({"run_completed", "run_aborted", "run_failed"})


def terminal_and_started(*, world: SidebarWorld, session_id: str) -> tuple[int, int]:
    """Count terminal run events and run starts in one session's history."""
    events = world.sidebar_events(sidebar_id=session_id)
    return (
        sum(1 for event in events if event.get("kind") in _TERMINAL_KINDS),
        sum(1 for event in events if event.get("kind") == "run_started"),
    )


async def test_sidebar_stays_responsive_during_independent_streams(tmp_path: Path) -> None:
    """With both streams held, resize, busy asks, a second launch and Escape all settle at once."""
    primary_release: asyncio.Event = asyncio.Event()
    sidebar_release: asyncio.Event = asyncio.Event()
    primary: GatedFauxChatModel = gated(content="Primary answer.", release=primary_release)
    sidebar: GatedFauxChatModel = gated(content="Sidebar answer.", release=sidebar_release)
    async with sidebar_world(tmp_path=tmp_path, models=[primary, sidebar]) as world:
        try:
            await world.submit(line="keep streaming please")
            await world.wait(
                description="primary run started and held",
                predicate=lambda: terminal_and_started(world=world, session_id=PRIMARY_ID) == (0, 1),
            )
            await world.submit(line=f"/sidebar {SUBJECT}")
            await world.wait(
                description="sidebar stream held", predicate=lambda: len(sidebar.provider_calls) == 1
            )
            screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
            assert world.session.is_running

            for width, height in ((70, 24), (120, 40)):
                await world.pilot.resize_terminal(width, height)
                await world.pilot.pause()
            assert world.progress_screen() is screen

            world.app.clear_notifications()
            await world.app._dispatch_slash_command(line="/sidebar a second one")
            await world.wait(
                description="busy notice", predicate=lambda: SIDEBAR_NOTICES["busy"] in world.notices()
            )
            assert len(world.sidebar_ids()) == 1

            world.app.clear_notifications()
            editor = screen.query_one("#sidebar-editor")
            editor.load_text("Is anyone there?")  # type: ignore[attr-defined]
            editor.focus()
            await world.pilot.press("enter")
            await world.wait(description="message accepted", predicate=lambda: editor.text == "")  # type: ignore[attr-defined]
            assert SIDEBAR_NOTICES["busy"] not in world.notices()

            await world.pilot.press("escape")
            await world.wait(
                description="turn stopped, text returned",
                predicate=lambda: editor.text == "Is anyone there?" and screen.sidebar_phase == "ready",  # type: ignore[attr-defined]
            )
            assert world.progress_screen() is screen, "Escape during a turn stops the turn, not the sidebar"

            await world.pilot.click("#end-sidebar")
            await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
            assert isinstance(world.app.focused, PromptInputComponent)
            assert world.session.is_running, "ending a sidebar never aborts the primary"
            (sidebar_id,) = world.sidebar_ids()
        finally:
            primary_release.set()
            sidebar_release.set()
        await world.wait(
            description="primary turn completed",
            predicate=lambda: terminal_and_started(world=world, session_id=PRIMARY_ID) == (1, 1),
        )
        await world.wait(
            description="sidebar finalized",
            predicate=lambda: world.sidebar_record(sidebar_id=sidebar_id)["sidebar"]["status"] == "completed",  # type: ignore[index]
        )
        terminal, started = terminal_and_started(world=world, session_id=sidebar_id)
        assert terminal == started == 1
        assert [
            event["kind"]
            for event in world.sidebar_events(sidebar_id=PRIMARY_ID)
            if event["kind"] in _TERMINAL_KINDS
        ] == ["run_completed"]


# ---------------------------------------------------------------------------
# A6
# ---------------------------------------------------------------------------


async def seed_compactable_primary(*, tmp_path: Path) -> None:
    """Write two real turns whose older one lies outside the retained token tail, so ``/compact`` has work."""
    store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=tmp_path / "history")
    await store.ensure_session(session_id=PRIMARY_ID, workdir=tmp_path, model_name=_PRIMARY_MODEL)
    for kind, turn, content, tokens in (
        ("user_message", "old", "an older question", 25_000),
        ("assistant_message", "old", "an older answer", 0),
        ("run_completed", "old", None, 0),
        ("user_message", "recent", "a recent question", 25_000),
        ("assistant_message", "recent", "a recent answer", 0),
        ("run_completed", "recent", None, 0),
    ):
        await store.append_event(
            event=SessionHistoryEventDAO(
                session_id=PRIMARY_ID,
                kind=kind,  # type: ignore[arg-type]
                turn_id=turn,
                sequence=1,
                payload=SessionHistoryEventPayloadDAO(content=content, token_usage=tokens),
            )
        )


async def test_sidebar_survives_compaction_and_joins_on_owner_change(tmp_path: Path) -> None:
    """Manual compaction never delays a sidebar; a second ``/compact`` is refused; ``/new`` joins the sidebar."""
    await seed_compactable_primary(tmp_path=tmp_path)
    compaction_started: asyncio.Event = asyncio.Event()
    compaction_release: asyncio.Event = asyncio.Event()
    compaction: GatedSummaryModel = GatedSummaryModel(
        summary="Summary of the older turn.",
        summary_started=compaction_started,
        summary_release=compaction_release,
    )
    releases: list[asyncio.Event] = [asyncio.Event(), asyncio.Event(), asyncio.Event()]
    sidebars: list[GatedFauxChatModel] = [
        gated(content=f"Sidebar {index}.", release=release) for index, release in enumerate(releases)
    ]
    async with sidebar_world(tmp_path=tmp_path, models=[compaction, *sidebars]) as world:
        try:
            await world.submit(line="/compact")
            await world.wait(
                description="compaction held at the provider", predicate=compaction_started.is_set
            )
            await world.submit(line=f"/sidebar {SUBJECT}")
            await world.wait(
                description="sidebar stream held", predicate=lambda: len(sidebars[0].provider_calls) == 1
            )
            assert world.progress_screen() is not None
            await world.pilot.click("#end-sidebar")
            await world.wait(description="sidebar ended", predicate=lambda: world.progress_screen() is None)
            await world.submit(line="/compact")
            await world.wait(
                description="second compaction refused",
                predicate=lambda: any(
                    text == "compaction is already running" for text, _ in transcript_lines(app=world.app)
                ),
            )
            assert not compaction_release.is_set()
        finally:
            compaction_release.set()
            releases[0].set()
        await world.wait(
            description="compaction finished",
            predicate=lambda: any(
                text.startswith("compaction complete") for text, _ in transcript_lines(app=world.app)
            ),
        )
        (first_id,) = world.sidebar_ids()
        await world.wait(
            description="first sidebar finalized",
            predicate=lambda: world.sidebar_record(sidebar_id=first_id)["sidebar"]["status"] == "completed",  # type: ignore[index]
        )
        # A second sidebar mid-stream when the owner changes: /new must join it before rebinding.
        await world.submit(line=f"/sidebar {SUBJECT}")
        await world.wait(
            description="second sidebar stream held", predicate=lambda: len(sidebars[1].provider_calls) == 1
        )
        (second_id,) = (identifier for identifier in world.sidebar_ids() if identifier != first_id)
        old_primary: str = world.session.session_id
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        try:
            await world.wait(
                description="second sidebar still finalizing or done",
                predicate=lambda: world.sidebar_record(sidebar_id=second_id)["sidebar"]["status"] in {"open", "completed"},  # type: ignore[index]
            )
            await world.submit(line="/new")
            await world.wait(
                description="owner rebound to the new session",
                predicate=lambda: world.app._workflow_observation_session_id not in {None, old_primary},
            )
            assert world.sidebar_record(sidebar_id=second_id)["sidebar"]["status"] == "completed"  # type: ignore[index]
            releases[1].set()
            # Quit while a sidebar of the new session is mid-stream: unmount joins it too.
            await world.wait(
                description="new session ready", predicate=lambda: world.app._sidebar is not None
            )
            await world.submit(line=f"/sidebar {SUBJECT}")
            await world.wait(
                description="third sidebar stream held",
                predicate=lambda: len(sidebars[2].provider_calls) == 1,
            )
            third_id: str = next(
                identifier
                for identifier in world.sidebar_ids()
                if identifier not in {first_id, second_id, world.app._session.session_id}
            )
        finally:
            releases[1].set()
    releases[2].set()
    assert (
        json.loads((tmp_path / "history" / third_id / "session.json").read_text(encoding="utf-8"))["sidebar"][
            "status"
        ]
        == "completed"
    )


# ---------------------------------------------------------------------------
# A1, A7
# ---------------------------------------------------------------------------

OTHER_ID: str = "8a1d3c77-52be-4f0e-9d46-1b7c2e9a4f60"
_SIDEBAR_FACTS_LEVEL = "medium"


def _log_text(*, screen: SessionProgressScreen) -> str:
    """Return everything the modal's transcript pane shows."""
    return "\n".join(strip.text for strip in screen._compositor.render_strips())


def _known_sidebar_rows(*, world: SidebarWorld) -> dict[str, WorkflowSessionRowDAO]:
    """Return the service's sidebar rows by session id, whether or not the list shows them."""
    service = world.app._workflow_app_service
    rows = () if service is None else service.current_list_snapshot().rows
    return {row.key.session_id: row for row in rows if row.key.is_sidebar}


def _open_row(*, world: SidebarWorld, key: object) -> None:
    """Select a list row exactly as the fleet panel does."""
    world.app.query_one(SubAgentFleetPanel).post_message(SubAgentFleetPanel.SessionSelected(key=key))  # type: ignore[arg-type]


async def test_sidebar_opens_with_a_code_block(tmp_path: Path) -> None:
    """Enter opens a sidebar about pasted code, and the model gets that code with its layout."""
    code: str = (
        "```python\nasync def start_api_workflow[R](\n    *, workflow_id: str, kwargs: dict[str, Any],\n"
        ") -> WorkflowHandleAsync[R]:\n"
        + "    # The run is owned by the API queue, so only the API process recovers it.\n" * 10
        + "    return await DBOS.enqueue_workflow_with_options_async(options, **kwargs)\n\n```"
    )
    release: asyncio.Event = asyncio.Event()
    release.set()
    provider: GatedFauxChatModel = gated(content="Because of the queue.", release=release)
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        await world.submit(line=f"/sidebar Why does this code read like this\n\n{code}\n")
        await world.wait(description="sidebar modal", predicate=lambda: world.progress_screen() is not None)
        (sidebar_id,) = world.sidebar_ids()
        await world.wait(
            description="answer stored",
            predicate=lambda: world.completed_runs(session_id=sidebar_id) == 1,
        )
        assert world.draft() == ""
        opening, question = provider.provider_calls[0][1:3]
        assert code in opening
        assert question == "Why does this code read like this"


async def test_sidebar_discusses_ends_and_reopens(tmp_path: Path) -> None:
    """A multiline sidebar answers twice, ends, and reopens read-only from the list with no model call."""
    release: asyncio.Event = asyncio.Event()
    release.set()
    provider: GatedFauxChatModel = gated(
        content="First answer.", release=release, contents=["Second answer."]
    )
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        await world.submit(line="/sidebar What are the\noptions for?")
        await world.wait(description="sidebar modal", predicate=lambda: world.progress_screen() is not None)
        screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
        key = screen.key
        (sidebar_id,) = world.sidebar_ids()
        assert key.session_id == sidebar_id
        await world.wait(
            description="first answer stored",
            predicate=lambda: world.completed_runs(session_id=sidebar_id) == 1,
        )
        editor = screen.query_one("#sidebar-editor")
        editor.load_text("And the second question?")  # type: ignore[attr-defined]
        editor.focus()
        await world.pilot.press("enter")
        await world.wait(
            description="second answer stored",
            predicate=lambda: world.completed_runs(session_id=sidebar_id) == 2,
        )
        assert [str(button.label) for button in screen.query(Button)] == ["End sidebar", "Send to parent"]
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        await world.wait(
            description="sidebar completed",
            predicate=lambda: world.sidebar_record(sidebar_id=sidebar_id)["sidebar"]["status"] == "completed",  # type: ignore[index]
        )
        assert world.sidebar_ids() == [sidebar_id], "both turns live in one sidebar history"
        calls: int = len(provider.provider_calls)

        panel: SubAgentFleetPanel = world.app.query_one(SubAgentFleetPanel)
        await world.wait(
            description="stored sidebar row listed",
            predicate=lambda: any(
                item.row.key == key and item.row.status == "completed" for item in panel._rows
            ),
        )
        (row,) = (item.row for item in panel._rows if item.row.key == key)
        assert row.task_summary == "[Sidebar] What are the options for?"

        _open_row(world=world, key=key)
        await world.wait(description="history opened", predicate=lambda: world.progress_screen() is not None)
        history: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
        await world.wait(
            description="answers painted",
            predicate=lambda: "Second answer." in _log_text(screen=history),
        )
        assert "First answer." in _log_text(screen=history)
        assert "primary_context" not in _log_text(screen=history)
        assert "sidebar_subject" not in _log_text(screen=history)
        assert [str(button.label) for button in history.query(Button)] == ["Close history"]
        assert not history.query("#sidebar-editor")
        assert len(provider.provider_calls) == calls, "reopening never calls the model"
        assert world.draft() == ""
        assert (
            world.session.channel_poller is None or await world.session.channel_poller.pending_prompts() == []
        )
        await world.pilot.press("escape")
        await world.wait(description="history closed", predicate=lambda: world.progress_screen() is None)

        first_call, second_call = provider.provider_calls[:2]
        first_operator_text: str = SUBJECT
        assert first_call[1].startswith("This is a sidebar discussion.")
        assert first_call[2] == first_operator_text
        assert second_call[-1] == "And the second question?"
        stored_user_messages: list[str] = [
            str(event["payload"].get("content", ""))  # type: ignore[union-attr, attr-defined]
            for event in world.sidebar_events(sidebar_id=sidebar_id)
            if event.get("kind") == "user_message"
        ]
        assert stored_user_messages == [first_operator_text, "And the second question?"]
        assert first_operator_text in second_call and "First answer." in second_call


async def _seed_sidebar(
    *,
    store: FilesystemSessionHistoryStore,
    tmp_path: Path,
    session_id: str,
    parent_id: str,
    status: str,
    subject: str,
    reply: Optional[str],
) -> None:
    """Write one real sidebar record, and its event log when ``reply`` is given."""
    from src.agents.slo_agent.history.dao import SidebarSessionDAO

    await store.ensure_session(
        session_id=session_id,
        workdir=tmp_path,
        model_name=_PRIMARY_MODEL,
        parent_session_id=parent_id,
        session_role="headless",
        sidebar=SidebarSessionDAO(sidebar_subject=subject, reasoning_level=_SIDEBAR_FACTS_LEVEL),  # type: ignore[arg-type]
    )
    if reply is not None:
        for kind, content in (("run_started", None), ("assistant_message", reply), ("run_completed", None)):
            await store.append_event(
                event=SessionHistoryEventDAO(
                    session_id=session_id,
                    kind=kind,  # type: ignore[arg-type]
                    turn_id="t1",
                    sequence=1,
                    payload=SessionHistoryEventPayloadDAO(content=content),
                )
            )
    if status != "open":
        await store.finalize_sidebar_session(
            session_id=session_id, parent_session_id=parent_id, status=status  # type: ignore[arg-type]
        )


async def test_sidebar_history_is_scoped_read_only_and_durable(tmp_path: Path) -> None:
    """Only the same parent's sidebars list; an open record with no owner is interrupted; unreadable logs say so."""
    ids: dict[str, str] = {
        name: str(__import__("uuid").uuid4()) for name in ("done", "open", "nolog", "other", "invalid")
    }
    history_root: Path = tmp_path / "history"
    store: FilesystemSessionHistoryStore = FilesystemSessionHistoryStore(root=history_root)
    await store.ensure_session(session_id=PRIMARY_ID, workdir=tmp_path, model_name=_PRIMARY_MODEL)
    await _seed_sidebar(
        store=store,
        tmp_path=tmp_path,
        session_id=ids["done"],
        parent_id=PRIMARY_ID,
        status="completed",
        subject="Done subject",
        reply="Stored reply.",
    )
    await _seed_sidebar(
        store=store,
        tmp_path=tmp_path,
        session_id=ids["open"],
        parent_id=PRIMARY_ID,
        status="open",
        subject="Open subject",
        reply="Half an answer.",
    )
    await _seed_sidebar(
        store=store,
        tmp_path=tmp_path,
        session_id=ids["nolog"],
        parent_id=PRIMARY_ID,
        status="completed",
        subject="No log subject",
        reply=None,
    )
    await _seed_sidebar(
        store=store,
        tmp_path=tmp_path,
        session_id=ids["other"],
        parent_id=OTHER_ID,
        status="completed",
        subject="Other parent subject",
        reply="Other reply.",
    )
    await store.ensure_session(
        session_id=ids["invalid"], workdir=tmp_path, model_name=_PRIMARY_MODEL, parent_session_id=PRIMARY_ID
    )
    invalid_path: Path = history_root / ids["invalid"] / "session.json"
    record: dict[str, object] = json.loads(invalid_path.read_text(encoding="utf-8"))
    record["sidebar"] = {"sidebar_subject": "", "reasoning_level": "nonsense"}
    invalid_path.write_text(json.dumps(record), encoding="utf-8")
    (history_root / ids["nolog"] / "events.jsonl").unlink(missing_ok=True)
    # Key by session id: every record is named session.json. The primary is excluded because app
    # startup legitimately records its startup notice; the sidebar records must stay byte-identical.
    sidebar_records: list[Path] = [history_root / session_id / "session.json" for session_id in ids.values()]
    before: dict[str, bytes] = {path.parent.name: path.read_bytes() for path in sidebar_records}

    provider: FauxChatModel = answer(content="never asked")
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        panel: SubAgentFleetPanel = world.app.query_one(SubAgentFleetPanel)
        await world.wait(
            description="stored rows known",
            predicate=lambda: len(_known_sidebar_rows(world=world)) == 3,
        )
        rows = _known_sidebar_rows(world=world)
        assert not any(item.row.key.is_sidebar for item in panel._rows), "earlier sidebars are not listed"
        assert set(rows) == {ids["done"], ids["open"], ids["nolog"]}
        assert rows[ids["done"]].status == "completed"
        assert rows[ids["open"]].status == "interrupted"
        assert rows[ids["nolog"]].status == "completed"
        assert rows[ids["done"]].task_summary == "[Sidebar] Done subject"

        _open_row(world=world, key=rows[ids["done"]].key)
        await world.wait(description="history opened", predicate=lambda: world.progress_screen() is not None)
        screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
        await world.wait(
            description="reply painted", predicate=lambda: "Stored reply." in _log_text(screen=screen)
        )
        assert [str(button.label) for button in screen.query(Button)] == ["Close history"]
        assert not screen.query("#sidebar-editor")
        await world.pilot.press("escape")
        await world.wait(description="history closed", predicate=lambda: world.progress_screen() is None)

        _open_row(world=world, key=rows[ids["open"]].key)
        await world.wait(
            description="open record opened", predicate=lambda: world.progress_screen() is not None
        )
        screen = world.progress_screen()  # type: ignore[assignment]
        await world.wait(
            description="reply painted", predicate=lambda: "Half an answer." in _log_text(screen=screen)
        )
        assert not screen.query("#sidebar-editor")
        await world.pilot.press("escape")
        await world.wait(description="closed", predicate=lambda: world.progress_screen() is None)

        _open_row(world=world, key=rows[ids["nolog"]].key)
        await world.wait(description="no-log opened", predicate=lambda: world.progress_screen() is not None)
        screen = world.progress_screen()  # type: ignore[assignment]
        await world.wait(
            description="unavailable notice",
            predicate=lambda: screen._snapshot is not None and screen._snapshot.availability == "unavailable",
        )
        await world.wait(
            description="unavailable painted",
            predicate=lambda: "Progress unavailable" in _log_text(screen=screen),
        )
        await world.pilot.press("escape")
        await world.wait(description="closed", predicate=lambda: world.progress_screen() is None)
        assert len(provider.queue) == 1, "history never calls the model"

    after: dict[str, bytes] = {path.parent.name: path.read_bytes() for path in sidebar_records}
    assert after == before, "viewing history never rewrites a record"

    async with sidebar_world(tmp_path=tmp_path, models=[answer(content="x")], session_id=OTHER_ID) as other:
        await other.wait(
            description="other parent's row known",
            predicate=lambda: set(_known_sidebar_rows(world=other)) == {ids["other"]},
        )
