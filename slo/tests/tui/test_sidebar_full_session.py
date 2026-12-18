"""Spec 120.a.3 acceptance: the sidebar is a full session.

Journeys drive the real ``SloTUI`` with Pilot, the real shared progress modal, a real
``SloAgentSession`` with its real tools, real JSONL history and the real SQLite queue under
``tmp_path``. Only the model provider is doubled. State is observed, never slept for.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from functools import partial
from collections.abc import Sequence
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from pydantic import Field

from src.agents.base import LLMBuildResult
from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import ChannelMessageDAO, NewMessageDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO, SessionHistoryEventPayloadDAO
from src.tui.sidebar.dao import SidebarAnswerDAO
from src.tui.sidebar.discussion import SidebarDiscussion
from src.tui.sidebar.errors import SIDEBAR_NOTICES
from src.tui.workflows.session_progress_screen import SessionProgressScreen
from tests.conftest import GatedFauxChatModel
from tests.tui.test_code_command import transcript_lines
from tests.tui.test_sidebar_discussion import PRIMARY_ID, SUBJECT, SidebarWorld, sidebar_world
from tests.tui.test_sidebar_live_transcript import painted
from tests.tui.test_sidebar_send_to_parent import queue_rows


class SwitchableModel(GatedFauxChatModel):
    """Gated double whose streaming calls fail while ``state["failing"]`` is set."""

    state: dict[str, bool] = Field(default_factory=dict, description="Shared switches, owned by the test.")

    def __init__(
        self,
        *,
        responses: Sequence[AIMessage],
        first_call_release: asyncio.Event,
        chunk_scripts: Optional[Sequence[Sequence[AIMessageChunk]]] = None,
    ) -> None:
        """Script the responses and the first-call hold, as the gated double does."""
        super().__init__(
            responses=responses, first_call_release=first_call_release, chunk_scripts=chunk_scripts
        )

    def bind_tools(self, tools: Sequence[object], *, tool_choice: Optional[str] = None, **kwargs: object) -> "SwitchableModel":  # type: ignore[override]
        """Return a clone that shares the call log and the failure switch."""
        clone: SwitchableModel = SwitchableModel(
            responses=list(self.queue),
            chunk_scripts=list(self.chunk_queue),
            first_call_release=self.first_call_release,
        )
        clone.bound_tools = list(tools)  # type: ignore[arg-type]
        clone.provider_calls = self.provider_calls
        clone.state = self.state
        return clone

    async def _astream(self, messages: list, stop: Optional[list[str]] = None, run_manager: object = None, **kwargs: object):  # type: ignore[no-untyped-def, override]
        """Fail while the switch is on; otherwise stream as the gated double does."""
        if self.state.get("failing"):
            self.provider_calls.append([str(message.content) for message in messages])
            raise ValueError("the provider is down")
        async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):  # type: ignore[arg-type]
            yield chunk


def model(*, responses: Sequence[AIMessage]) -> SwitchableModel:
    """Return a released provider double that answers with ``responses`` in order."""
    release: asyncio.Event = asyncio.Event()
    release.set()
    return SwitchableModel(responses=list(responses), first_call_release=release)


def say(*, text: str) -> AIMessage:
    """Return a plain answer."""
    return FauxChatModel.assistant_message(content=text)


def call(*, name: str, args: dict[str, object], call_id: str = "call-1") -> AIMessage:
    """Return an assistant message that calls one tool."""
    return FauxChatModel.assistant_message(
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}]
    )


def sidebar_id_of(*, world: SidebarWorld) -> str:
    """Return the id of the one sidebar history folder."""
    (sidebar_id,) = world.sidebar_ids()
    return sidebar_id


async def open_sidebar(*, world: SidebarWorld, subject: str = SUBJECT) -> SessionProgressScreen:
    """Start ``/sidebar`` and return its modal."""
    await world.submit(line=f"/sidebar {subject}")
    await world.wait(description="sidebar modal", predicate=lambda: world.progress_screen() is not None)
    return world.progress_screen()  # type: ignore[return-value]


def completed(*, world: SidebarWorld) -> int:
    """Count the finished turns of the one sidebar."""
    ids: list[str] = world.sidebar_ids()
    return world.completed_runs(session_id=ids[0]) if ids else 0


async def ask(*, world: SidebarWorld, screen: SessionProgressScreen, text: str) -> None:
    """Type one question into the sidebar editor and press Enter."""
    editor = screen.query_one("#sidebar-editor")
    editor.load_text(text)  # type: ignore[attr-defined]
    editor.focus()
    await world.pilot.press("enter")


def event_kinds(*, world: SidebarWorld) -> list[str]:
    """Return the event kinds of the one sidebar's history."""
    return [str(event["kind"]) for event in world.sidebar_events(sidebar_id=sidebar_id_of(world=world))]


# ---------------------------------------------------------------------------
# A1, A2
# ---------------------------------------------------------------------------


async def test_sidebar_answers_from_a_real_tool_result(tmp_path: Path) -> None:
    """A1: the model's `read` runs; the next request carries the file's real text; history records both."""
    (tmp_path / "notes.txt").write_text("the secret is MAGENTA-7\n", encoding="utf-8")
    provider = model(
        responses=[
            call(name="read", args={"path": str(tmp_path / "notes.txt")}),
            say(text="The secret is MAGENTA-7."),
        ]
    )
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(
            description="answer painted",
            predicate=lambda: "The secret is MAGENTA-7." in painted(screen=screen),
        )
        assert "read" in painted(screen=screen)
        assert any("MAGENTA-7" in text for text in provider.provider_calls[1])
        kinds: list[str] = event_kinds(world=world)
        assert "tool_call" in kinds and "tool_result" in kinds
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


async def test_sidebar_chains_tool_calls(tmp_path: Path) -> None:
    """A2: `grep` then `read` run in order and the second request carries the first result."""
    (tmp_path / "catalogue.md").write_text("field_catalogue lives in SECTION-4.2\n", encoding="utf-8")
    provider = model(
        responses=[
            call(name="grep", args={"pattern": "field_catalogue", "path": str(tmp_path)}, call_id="c1"),
            call(name="read", args={"path": str(tmp_path / "catalogue.md")}, call_id="c2"),
            say(text="Done."),
        ]
    )
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="answer painted", predicate=lambda: "Done." in painted(screen=screen))
        assert any("catalogue.md" in text for text in provider.provider_calls[1])
        assert any("SECTION-4.2" in text for text in provider.provider_calls[2])
        events = world.sidebar_events(sidebar_id=sidebar_id_of(world=world))
        called: list[str] = [str(e["payload"].get("tool_name")) for e in events if e["kind"] == "tool_call"]  # type: ignore[union-attr, attr-defined]
        assert called == ["grep", "read"]
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A3
# ---------------------------------------------------------------------------


async def test_sidebar_has_the_main_session_capabilities(tmp_path: Path) -> None:
    """A3: a main session and a sidebar built from the same parent have the same tools and prompt."""
    parent_model = model(responses=[])
    sidebar_model = model(responses=[say(text="Hello.")])
    async with sidebar_world(tmp_path=tmp_path, models=[parent_model, sidebar_model]) as world:
        parent_agent: SloAgent = world.session.agent
        screen = await open_sidebar(world=world)
        await world.wait(description="answer painted", predicate=lambda: "Hello." in painted(screen=screen))
        live = world.app._sidebar._live  # type: ignore[union-attr]
        assert live is not None and live.session is not None
        sidebar_agent: SloAgent = live.session.agent
        assert sorted(tool.name for tool in sidebar_agent.tools) == sorted(
            tool.name for tool in parent_agent.tools
        )
        assert "spawn_sub_agents" in {tool.name for tool in sidebar_agent.tools}
        assert sidebar_agent._system_prompt == parent_agent._system_prompt
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A4
# ---------------------------------------------------------------------------


async def test_parent_context_stays_clean(tmp_path: Path) -> None:
    """A4: a sidebar that runs tools while the parent streams leaves the parent's history, queue and requests alone."""
    (tmp_path / "private.txt").write_text("SIDEBAR-ONLY-CONTENT\n", encoding="utf-8")
    parent_release: asyncio.Event = asyncio.Event()
    parent_model = SwitchableModel(
        responses=[say(text="parent one"), say(text="parent two")], first_call_release=parent_release
    )
    sidebar_model = model(
        responses=[call(name="read", args={"path": str(tmp_path / "private.txt")}), say(text="Sidebar done.")]
    )
    async with sidebar_world(tmp_path=tmp_path, models=[parent_model, sidebar_model]) as world:
        try:
            await world.submit(line="parent question")
            await world.wait(
                description="parent held", predicate=lambda: len(parent_model.provider_calls) == 1
            )
            screen = await open_sidebar(world=world)
            await world.wait(
                description="sidebar done", predicate=lambda: "Sidebar done." in painted(screen=screen)
            )
        finally:
            parent_release.set()
        await world.wait(
            description="parent turn done",
            predicate=lambda: world.completed_runs(session_id=PRIMARY_ID) == 1,
        )
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        await world.submit(line="parent again")
        await world.wait(
            description="second parent turn done",
            predicate=lambda: world.completed_runs(session_id=PRIMARY_ID) == 2,
        )
        parent_log: str = (tmp_path / "history" / PRIMARY_ID / "events.jsonl").read_text(encoding="utf-8")
        assert "SIDEBAR-ONLY-CONTENT" not in parent_log and "Sidebar done." not in parent_log
        assert all(
            "SIDEBAR-ONLY-CONTENT" not in text
            for call_texts in parent_model.provider_calls
            for text in call_texts
        )
        assert all(SUBJECT not in text for call_texts in parent_model.provider_calls for text in call_texts)
        assert queue_rows(world=world) == [
            row for row in queue_rows(world=world) if row[1] in {"parent question", "parent again"}
        ]


# ---------------------------------------------------------------------------
# A5
# ---------------------------------------------------------------------------


async def test_failed_turn_keeps_the_users_text(tmp_path: Path) -> None:
    """A5: after a turn fails, the next request still contains the text the user pasted."""
    provider = model(responses=[say(text="First."), say(text="After the failure.")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="first answer", predicate=lambda: "First." in painted(screen=screen))
        await world.wait(
            description="ready",
            predicate=lambda: screen._snapshot is not None and screen._snapshot.sidebar_phase == "ready",
        )
        provider.state["failing"] = True
        await ask(world=world, screen=screen, text="PASTED-LOG-TEXT please explain")
        await world.wait(
            description="failure shown",
            predicate=lambda: "(could not recover automatically)" in painted(screen=screen),
        )
        provider.state["failing"] = False
        await world.wait(
            description="ready again",
            predicate=lambda: screen._snapshot is not None and screen._snapshot.sidebar_phase == "ready",
        )
        await ask(world=world, screen=screen, text="and now?")
        await world.wait(
            description="answer after failure",
            predicate=lambda: "After the failure." in painted(screen=screen),
        )
        assert any("PASTED-LOG-TEXT please explain" in text for text in provider.provider_calls[-1])
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A6
# ---------------------------------------------------------------------------


async def test_opening_is_replayed_once_and_compacted(tmp_path: Path) -> None:
    """A6: the opening is in every request once before compaction, and the summary covers it afterwards."""
    big: str = "x" * 40_000
    provider = model(
        responses=[
            say(text=f"one {big}"),
            say(text=f"two {big}"),
            say(text=f"three {big}"),
            say(text="SUMMARY-TEXT"),
            say(text="four"),
            say(text="spare"),
            say(text="spare"),
        ]
    )
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="turn 1", predicate=lambda: completed(world=world) == 1)
        for turn, text in ((2, "second question"), (3, "third question")):
            await world.wait(
                description="ready",
                predicate=lambda: screen._snapshot is not None and screen._snapshot.sidebar_phase == "ready",
            )
            await ask(world=world, screen=screen, text=text)
            await world.wait(
                description=f"turn {turn}",
                predicate=partial(lambda expected: completed(world=world) == expected, turn),
            )
        marker: str = "This is a sidebar discussion."
        for request in provider.provider_calls[:3]:
            assert len([text for text in request if text.startswith(marker)]) == 1
        live = world.app._sidebar._live  # type: ignore[union-attr]
        assert live is not None and live.session is not None
        session: SloAgentSession = live.session
        await world.wait(description="turn fully over", predicate=lambda: not session.is_running)
        result = await session.compact_context()
        assert result.status == "compacted", result.detail
        await world.wait(
            description="ready after compaction",
            predicate=lambda: screen._snapshot is not None and screen._snapshot.sidebar_phase == "ready",
        )
        await ask(world=world, screen=screen, text="fourth question")
        await world.wait(
            description="turn 4",
            predicate=lambda: len(provider.provider_calls) == 4
            and event_kinds(world=world)[-1] == "run_completed",
        )
        last: list[str] = provider.provider_calls[-1]
        assert not any(text.startswith(marker) for text in last)
        assert any("SUMMARY-TEXT" in text for text in last)
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A7
# ---------------------------------------------------------------------------


def _is_gone(*, pid: int) -> bool:
    """Return whether a process no longer runs."""
    try:
        stat_text: str = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return True
    return stat_text.rsplit(")", 1)[1].split()[0] in {"Z", "X"}


async def test_end_leaves_no_process(tmp_path: Path) -> None:
    """A7: ending the sidebar while `bash` runs kills its processes; the parent keeps streaming."""
    shell_pid: Path = tmp_path / "shell.pid"
    child_pid: Path = tmp_path / "child.pid"
    command: str = f"echo $$ > {shell_pid}; sleep 300 & echo $! > {child_pid}; wait"
    parent_release: asyncio.Event = asyncio.Event()
    parent_model = SwitchableModel(responses=[say(text="parent done")], first_call_release=parent_release)
    sidebar_model = model(responses=[call(name="bash", args={"command": command}), say(text="unused")])
    pids: list[int] = []
    async with sidebar_world(tmp_path=tmp_path, models=[parent_model, sidebar_model]) as world:
        try:
            await world.submit(line="parent question")
            await world.wait(
                description="parent held", predicate=lambda: len(parent_model.provider_calls) == 1
            )
            await open_sidebar(world=world)
            await world.wait(
                description="command running",
                predicate=lambda: shell_pid.exists()
                and child_pid.exists()
                and bool(child_pid.read_text().strip())
                and bool(shell_pid.read_text().strip()),
            )
            pids = [int(shell_pid.read_text().strip()), int(child_pid.read_text().strip())]
            await world.pilot.click("#end-sidebar")
            await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
            sidebar_id: str = sidebar_id_of(world=world)
            await world.wait(
                description="sidebar completed",
                predicate=lambda: world.sidebar_record(sidebar_id=sidebar_id)["sidebar"]["status"] == "completed",  # type: ignore[index]
            )
            await world.wait(
                description="processes gone", predicate=lambda: all(_is_gone(pid=pid) for pid in pids)
            )
            assert not parent_release.is_set() and world.completed_runs(session_id=PRIMARY_ID) == 0
        finally:
            parent_release.set()
            for pid in pids:
                if not _is_gone(pid=pid):
                    os.kill(pid, 9)


# ---------------------------------------------------------------------------
# A8
# ---------------------------------------------------------------------------


async def test_agent_is_built_off_the_ui_thread(tmp_path: Path) -> None:
    """A8: the sidebar's agent is built on a worker thread; typing works while the build is held."""
    entered, release = threading.Event(), threading.Event()
    build_threads: list[str] = []
    provider = model(responses=[say(text="Built.")])

    def held_factory(**_kwargs: object) -> LLMBuildResult:
        build_threads.append(threading.current_thread().name)
        entered.set()
        release.wait(timeout=15.0)
        return LLMBuildResult(llm=provider, supports_explicit_caching=False)

    async with sidebar_world(tmp_path=tmp_path, models=[]) as world:
        ui_thread: str = threading.current_thread().name
        with patch("src.agents.slo_agent.graph.LLMFactory.create", side_effect=held_factory):
            try:
                screen = await open_sidebar(world=world)
                await world.wait(description="build started", predicate=entered.is_set)
                editor = screen.query_one("#sidebar-editor")
                editor.focus()
                await world.pilot.press("a", "b")
                await world.wait(description="typing works while the build is held", predicate=lambda: editor.text == "ab")  # type: ignore[attr-defined]
            finally:
                release.set()
            await world.wait(
                description="answer painted", predicate=lambda: "Built." in painted(screen=screen)
            )
        assert build_threads and build_threads[0] != ui_thread
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A9
# ---------------------------------------------------------------------------


async def test_sidebar_cannot_message_the_parent(tmp_path: Path) -> None:
    """A9: `send_message(to="parent")` is refused and the parent's queue stays empty."""
    provider = model(
        responses=[
            call(name="send_message", args={"to": "parent", "text": "hello parent"}),
            say(text="Refused."),
        ]
    )
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="answer painted", predicate=lambda: "Refused." in painted(screen=screen))
        assert any("not_allowed" in text for text in provider.provider_calls[1])
        assert queue_rows(world=world) == []
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A10
# ---------------------------------------------------------------------------

_PLUGIN: str = '''
from pathlib import Path

from langchain_core.tools import tool

LOG = Path(__file__).with_name("plugin-loads.log")


@tool
def shared__ping(text: str) -> str:
    """Echo one text (test plugin tool).

    Args:
        text (str): Text to echo.

    Returns:
        str: The text.
    """
    return f"pong {text}"


def register(slo):
    """Record this load, then register one tool."""
    with LOG.open("a", encoding="utf-8") as stream:
        stream.write("loaded\\n")
    slo.register_tool(tool=shared__ping)
'''


async def test_sidebar_reuses_loaded_plugins(tmp_path: Path) -> None:
    """A10: the plugin's code runs once; the sidebar has the plugin tool and the parent keeps its own."""
    plugin_path: Path = tmp_path / "shared_plugin.py"
    plugin_path.write_text(_PLUGIN, encoding="utf-8")
    primary: SloAgentSession = SloAgentSession(
        workdir=tmp_path,
        session_id=PRIMARY_ID,
        config=SessionConfigDAO(
            workdir=tmp_path,
            model_name="gpt-5.4",
            enable_history=True,
            history_root=tmp_path / "history",
            session_id=PRIMARY_ID,
        ),
        enable_history=True,
        plugin_paths=[plugin_path],
        plugin_loader_kwargs={
            "managed_root": tmp_path / "no-managed",
            "trust_store_path": tmp_path / "no-trust.json",
        },
    )
    provider = model(responses=[call(name="shared__ping", args={"text": "x"}), say(text="Plugin ok.")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider], session=primary) as world:
        screen = await open_sidebar(world=world)
        await world.wait(
            description="answer painted", predicate=lambda: "Plugin ok." in painted(screen=screen)
        )
        assert any("pong x" in text for text in provider.provider_calls[1])
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        sidebar_id: str = sidebar_id_of(world=world)
        await world.wait(
            description="sidebar completed",
            predicate=lambda: world.sidebar_record(sidebar_id=sidebar_id)["sidebar"]["status"] == "completed",  # type: ignore[index]
        )
        assert (tmp_path / "plugin-loads.log").read_text(encoding="utf-8").count("loaded") == 1
        assert "shared__ping" in primary._runtime_tool_names()


# ---------------------------------------------------------------------------
# A11
# ---------------------------------------------------------------------------


async def test_sidebar_needs_the_queue(tmp_path: Path) -> None:
    """A11: with the queue unavailable the sidebar fails with a notice and the parent is unaffected."""
    blocker: Path = tmp_path / "not-a-directory"
    blocker.write_text("a file where the channel database directory should be", encoding="utf-8")
    unusable: ChannelGateway = ChannelGateway(repository=ChannelRepository(db_path=blocker / "channels.db"))
    provider = model(responses=[say(text="never asked")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider], channel_gateway=unusable) as world:
        assert world.app._channel_adapter is None
        await open_sidebar(world=world)
        await world.wait(
            description="queue notice",
            predicate=lambda: SIDEBAR_NOTICES["queue_unavailable"] in world.notices(),
        )
        assert (
            SIDEBAR_NOTICES["queue_unavailable"] == "Sidebar needs the message queue, which is unavailable."
        )
        assert provider.provider_calls == []
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        sidebar_id: str = sidebar_id_of(world=world)
        await world.wait(
            description="sidebar failed",
            predicate=lambda: world.sidebar_record(sidebar_id=sidebar_id)["sidebar"]["status"] == "failed",  # type: ignore[index]
        )
        assert world.completed_runs(session_id=PRIMARY_ID) == 0
        assert json.loads((tmp_path / "history" / sidebar_id / "session.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 120.a.6 A8 — an answer that only wrote its tool calls as text is not offered for sending
# ---------------------------------------------------------------------------


async def test_unexecuted_tool_calls_offer_no_send(tmp_path: Path) -> None:
    """A tool call written as answer text offers no Send and shows why."""
    text: str = 'Let me look.\n<invoke name="read">\n<parameter name="path">x</parameter>'
    provider = model(responses=[say(text=text)])
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(
            description="hint offered",
            predicate=lambda: screen._snapshot is not None
            and screen._snapshot.sidebar_send_hint == "This answer contains tool calls that never ran.",
        )
        assert screen._snapshot is not None and screen._snapshot.sidebar_send_action == "none"
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# Ending at awkward moments
# ---------------------------------------------------------------------------


def _stored_status(*, tmp_path: Path, sidebar_id: str) -> str:
    """Read one sidebar's stored status."""
    record = json.loads((tmp_path / "history" / sidebar_id / "session.json").read_text(encoding="utf-8"))
    return str(record["sidebar"]["status"])


@pytest.mark.parametrize("ending", ["new", "quit"])
async def test_leaving_while_a_sidebar_tool_runs_does_not_hang(tmp_path: Path, ending: str) -> None:
    """``/new`` and quit join a sidebar whose `bash` is still running: no process, a stored status."""
    shell_pid: Path = tmp_path / "shell.pid"
    provider = model(
        responses=[
            call(name="bash", args={"command": f"echo $$ > {shell_pid}; sleep 300"}),
            say(text="unused"),
        ]
    )
    pid: Optional[int] = None
    try:
        async with asyncio.timeout(40.0):
            async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
                await open_sidebar(world=world)
                await world.wait(
                    description="command running",
                    predicate=lambda: shell_pid.exists() and bool(shell_pid.read_text().strip()),
                )
                pid = int(shell_pid.read_text().strip())
                sidebar_id: str = sidebar_id_of(world=world)
                if ending == "new":
                    await world.app._start_new_session(requested_name=None)
                    await world.wait(
                        description="owner rebound to the new session",
                        predicate=lambda: world.app._workflow_observation_session_id
                        not in {None, PRIMARY_ID},
                    )
                    assert _stored_status(tmp_path=tmp_path, sidebar_id=sidebar_id) == "completed"
                    assert _is_gone(pid=pid)
        assert _stored_status(tmp_path=tmp_path, sidebar_id=sidebar_id) == "completed"
        assert _is_gone(pid=pid)
        assert len(provider.provider_calls) == 1
    finally:
        if pid is not None and not _is_gone(pid=pid):
            os.kill(pid, 9)


class HeldSendGateway(ChannelGateway):
    """Real gateway with a slow send: the row lands after the sidebar was ended, the caller hears later still."""

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Start holding."""
        super().__init__(repository=repository)
        self.send_entered: asyncio.Event = asyncio.Event()
        self.send_release: asyncio.Event = asyncio.Event()
        self.send_returns: asyncio.Event = asyncio.Event()

    async def send(self, *, new: NewMessageDAO) -> ChannelMessageDAO:
        """Hold, store the row as usual, then keep the caller waiting until it is cancelled."""
        self.send_entered.set()
        await self.send_release.wait()
        stored: ChannelMessageDAO = await super().send(new=new)
        await self.send_returns.wait()
        return stored


async def test_a_prompt_stored_after_the_end_never_runs(tmp_path: Path) -> None:
    """Ending while the first prompt is being queued asks no model and still finishes."""
    gateway: HeldSendGateway = HeldSendGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    model_release: asyncio.Event = asyncio.Event()
    provider = SwitchableModel(responses=[say(text="never asked")], first_call_release=model_release)
    async with sidebar_world(tmp_path=tmp_path, models=[provider], channel_gateway=gateway) as world:
        try:
            await open_sidebar(world=world)
            await world.wait(description="prompt being queued", predicate=gateway.send_entered.is_set)
            sidebar_id: str = sidebar_id_of(world=world)
            live = world.app._sidebar._live  # type: ignore[union-attr]
            assert live is not None and live.session is not None
            poller = live.session.channel_poller
            assert poller is not None
            await world.pilot.click("#end-sidebar")
            await world.wait(description="delivery paused", predicate=lambda: poller.paused is not None)
            gateway.send_release.set()
            await world.wait(
                description="sidebar completed",
                predicate=lambda: _stored_status(tmp_path=tmp_path, sidebar_id=sidebar_id) == "completed",
            )
            assert provider.provider_calls == []
        finally:
            gateway.send_release.set()
            gateway.send_returns.set()
            model_release.set()


# ---------------------------------------------------------------------------
# The main session's queue and screen
# ---------------------------------------------------------------------------


class RepairableGateway(ChannelGateway):
    """Real gateway that cannot open until the test repairs it."""

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Start broken."""
        super().__init__(repository=repository)
        self.broken: bool = True

    async def open(self) -> None:
        """Fail while broken; open the real database afterwards."""
        if self.broken:
            raise OSError("the queue is unavailable")
        await super().open()


async def test_opening_the_sidebar_queue_leaves_the_main_session_as_it_was(tmp_path: Path) -> None:
    """A main session without a queue gets neither a channel with no poller nor another notice."""
    gateway: RepairableGateway = RepairableGateway(
        repository=ChannelRepository(db_path=tmp_path / "channels.db")
    )
    provider = model(responses=[say(text="Sidebar works.")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider], channel_gateway=gateway) as world:
        assert world.app._channel_adapter is None and world.session.channel_poller is None
        before: list[tuple[str, str]] = transcript_lines(app=world.app)
        await open_sidebar(world=world)
        await world.wait(
            description="queue notice",
            predicate=lambda: SIDEBAR_NOTICES["queue_unavailable"] in world.notices(),
        )
        assert transcript_lines(app=world.app) == before
        await world.pilot.click("#end-sidebar")
        await world.wait(
            description="first sidebar over",
            predicate=lambda: world.app._sidebar is not None and world.app._sidebar._live is None,
        )
        gateway.broken = False
        screen = await open_sidebar(world=world)
        await world.wait(
            description="answer painted", predicate=lambda: "Sidebar works." in painted(screen=screen)
        )
        assert world.app._channel_adapter is None
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# Send to parent: which answer is the latest
# ---------------------------------------------------------------------------


def _stored(*, kind: str, turn_id: str, content: Optional[str] = None) -> SessionHistoryEventDAO:
    """Return one stored event of a sidebar turn."""
    return SessionHistoryEventDAO(
        session_id="s", turn_id=turn_id, kind=kind, payload=SessionHistoryEventPayloadDAO(content=content)  # type: ignore[arg-type]
    )


def test_latest_answer_is_the_last_turns_even_without_its_question() -> None:
    """A retry after compaction stores no second question, and a long turn's question may be out of the window."""
    failed: list[SessionHistoryEventDAO] = [
        _stored(kind="run_started", turn_id="t1"),
        _stored(kind="user_message", turn_id="t1", content="question"),
        _stored(kind="run_failed", turn_id="t1"),
    ]
    retried: list[SessionHistoryEventDAO] = [
        _stored(kind="run_started", turn_id="t2"),
        _stored(kind="assistant_message", turn_id="t2", content="the answer"),
        _stored(kind="run_completed", turn_id="t2"),
    ]
    expected: SidebarAnswerDAO = SidebarAnswerDAO(turn_id="t2", text="the answer")

    assert SidebarDiscussion._answer_of_latest_turn(events=failed + retried) == expected
    assert SidebarDiscussion._answer_of_latest_turn(events=retried[1:]) == expected
    assert SidebarDiscussion._answer_of_latest_turn(events=retried + failed) is None
    assert SidebarDiscussion._answer_of_latest_turn(events=retried + failed[:1]) is None
