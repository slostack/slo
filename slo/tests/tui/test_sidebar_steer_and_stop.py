"""Spec 120.a.4 acceptance: steer or stop one running sidebar turn.

Journeys drive the real ``SloTUI`` with Pilot, the real shared progress modal, a real
``SloAgentSession`` with its real ``bash`` tool, real JSONL history and the real SQLite queue
under ``tmp_path``. Only the model provider is doubled. State is observed, never slept for.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from textual.widgets import Button

from tests.tui.test_sidebar_discussion import PRIMARY_ID, SidebarWorld, sidebar_world
from tests.tui.test_sidebar_full_session import (
    SwitchableModel,
    _is_gone,
    ask,
    call,
    completed,
    event_kinds,
    model,
    open_sidebar,
    say,
    sidebar_id_of,
)
from tests.tui.test_sidebar_live_transcript import painted
from tests.tui.test_sidebar_send_to_parent import queue_rows
from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.channels.dao import ChannelDAO, ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.tui.sidebar.turn_runner import SidebarTurnRunner
from src.tui.workflows.dao import SidebarPhase
from src.tui.workflows.session_progress_screen import SessionProgressScreen


def _held_command(*, started: Path, release: Path) -> str:
    """Return a real shell command that runs until the test creates ``release``."""
    return f"touch {started}; while [ ! -f {release} ]; do sleep 0.1; done"


def _phase_is(*, screen: SessionProgressScreen, phase: str) -> bool:
    """Return whether the modal currently acts on ``phase``."""
    return screen.sidebar_phase == phase


def _history_mentions(*, world: SidebarWorld, text: str) -> list[str]:
    """Return the kinds of the sidebar's user and steering records that carry ``text``."""
    return [
        str(event["kind"])
        for event in world.sidebar_events(sidebar_id=sidebar_id_of(world=world))
        if event["kind"] in {"user_message", "steering_message"} and text in json.dumps(event)
    ]


async def _end_and_wait(*, world: SidebarWorld) -> None:
    """Wait until the sidebar is idle, press Escape, and wait for the modal to go."""
    screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
    await world.wait(
        description="idle before ending", predicate=lambda: _phase_is(screen=screen, phase="ready")
    )
    await world.pilot.press("escape")
    await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)


# ---------------------------------------------------------------------------
# A1
# ---------------------------------------------------------------------------


async def test_enter_steers_the_running_turn(tmp_path: Path) -> None:
    """A1: Enter during a tool call reaches the next model request of the same turn."""
    started, release = tmp_path / "started", tmp_path / "release"
    command: str = _held_command(started=started, release=release)
    provider = model(responses=[call(name="bash", args={"command": command}), say(text="Listing now.")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="command running", predicate=started.exists)
            await ask(world=world, screen=screen, text="skip that, just list the files")
            await world.wait(
                description="message waiting shown",
                predicate=lambda: "1 message waiting" in painted(screen=screen),
            )
            assert screen.query_one("#sidebar-editor").text == ""  # type: ignore[attr-defined]
        finally:
            release.write_text("go", encoding="utf-8")
        await world.wait(
            description="answer painted", predicate=lambda: "Listing now." in painted(screen=screen)
        )
        assert len(provider.provider_calls) == 2
        assert any("skip that, just list the files" in text for text in provider.provider_calls[1])
        assert "steering_message" in event_kinds(world=world)
        assert "message waiting" not in painted(screen=screen)
        await world.wait(description="turn recorded", predicate=lambda: completed(world=world) == 1)
        await _end_and_wait(world=world)


# ---------------------------------------------------------------------------
# A2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["escape", "ctrl+c"])
async def test_escape_stops_one_turn(tmp_path: Path, key: str) -> None:
    """A2: the stop key during `bash` aborts the turn, kills its processes, keeps the sidebar open."""
    shell_pid, child_pid = tmp_path / "shell.pid", tmp_path / "child.pid"
    command: str = f"echo $$ > {shell_pid}; sleep 300 & echo $! > {child_pid}; wait"
    provider = model(responses=[call(name="bash", args={"command": command}), say(text="Second answer.")])
    pids: list[int] = []
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(
                description="command running",
                predicate=lambda: child_pid.exists()
                and bool(child_pid.read_text().strip())
                and bool(shell_pid.read_text().strip()),
            )
            pids = [int(shell_pid.read_text().strip()), int(child_pid.read_text().strip())]
            await world.pilot.press(key)
            await world.wait(
                description="run aborted", predicate=lambda: "run_aborted" in event_kinds(world=world)
            )
            await world.wait(
                description="processes gone", predicate=lambda: all(_is_gone(pid=pid) for pid in pids)
            )
            await world.wait(
                description="ready again", predicate=lambda: _phase_is(screen=screen, phase="ready")
            )
            assert world.progress_screen() is screen
            assert painted(screen=screen).count("(aborted)") == 1
            await ask(world=world, screen=screen, text="next question")
            await world.wait(
                description="next answer", predicate=lambda: "Second answer." in painted(screen=screen)
            )
            assert painted(screen=screen).count("(aborted)") == 1
            await _end_and_wait(world=world)
        finally:
            for pid in pids:
                if not _is_gone(pid=pid):
                    os.kill(pid, 9)


async def test_stop_before_the_first_event_ends_ready_with_the_queue_resumed(tmp_path: Path) -> None:
    """A stop while the model has sent nothing still ends `ready`, and the next question runs."""
    gate: asyncio.Event = asyncio.Event()
    provider = SwitchableModel(responses=[say(text="One."), say(text="Two.")], first_call_release=gate)
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="model reached", predicate=lambda: len(provider.provider_calls) == 1)
            await world.pilot.press("escape")
            await world.wait(
                description="ready again", predicate=lambda: _phase_is(screen=screen, phase="ready")
            )
            assert world.progress_screen() is screen
        finally:
            gate.set()
        await ask(world=world, screen=screen, text="again")
        await world.wait(description="next turn finished", predicate=lambda: completed(world=world) >= 1)
        await world.wait(description="ready again", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        assert len(provider.provider_calls) == 2
        assert _history_mentions(world=world, text="again") == ["user_message"]
        await _end_and_wait(world=world)


async def test_stop_then_end_sidebar_ends_without_hanging(tmp_path: Path) -> None:
    """Escape followed at once by End sidebar: the end wins and nothing is left running."""
    shell_pid, child_pid = tmp_path / "shell.pid", tmp_path / "child.pid"
    command: str = f"echo $$ > {shell_pid}; sleep 300 & echo $! > {child_pid}; wait"
    provider = model(responses=[call(name="bash", args={"command": command}), say(text="unused")])
    pids: list[int] = []
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(
                description="command running",
                predicate=lambda: child_pid.exists()
                and bool(child_pid.read_text().strip())
                and bool(shell_pid.read_text().strip()),
            )
            pids = [int(shell_pid.read_text().strip()), int(child_pid.read_text().strip())]
            await world.pilot.press("escape")
            await world.wait(
                description="stopping", predicate=lambda: _phase_is(screen=screen, phase="stopping")
            )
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
        finally:
            for pid in pids:
                if not _is_gone(pid=pid):
                    os.kill(pid, 9)


# ---------------------------------------------------------------------------
# A3
# ---------------------------------------------------------------------------


async def test_double_escape_does_not_end(tmp_path: Path) -> None:
    """A3: a second Escape while the turn is stopping does not end the sidebar."""
    started, release = tmp_path / "started", tmp_path / "release"
    command: str = _held_command(started=started, release=release)
    provider = model(responses=[call(name="bash", args={"command": command}), say(text="unused")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="command running", predicate=started.exists)
            await world.pilot.press("escape", "escape")
            await world.wait(
                description="ready again", predicate=lambda: _phase_is(screen=screen, phase="ready")
            )
            assert world.progress_screen() is screen
            await _end_and_wait(world=world)
        finally:
            release.write_text("go", encoding="utf-8")


# ---------------------------------------------------------------------------
# A4
# ---------------------------------------------------------------------------


async def test_stop_returns_untaken_text(tmp_path: Path) -> None:
    """A4: a waiting message goes back to the editor above the draft, and is never sent."""
    started, release = tmp_path / "started", tmp_path / "release"
    command: str = _held_command(started=started, release=release)
    provider = model(responses=[call(name="bash", args={"command": command}), say(text="unused")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="command running", predicate=started.exists)
            await ask(world=world, screen=screen, text="steer me")
            await world.wait(
                description="message waiting shown",
                predicate=lambda: "1 message waiting" in painted(screen=screen),
            )
            editor = screen.query_one("#sidebar-editor")
            editor.load_text("my draft")  # type: ignore[attr-defined]
            await world.pilot.press("escape")
            await world.wait(
                description="ready again", predicate=lambda: _phase_is(screen=screen, phase="ready")
            )
            assert editor.text == "steer me\n\nmy draft"  # type: ignore[attr-defined]
            assert _history_mentions(world=world, text="steer me") == []
            assert "message waiting" not in painted(screen=screen)
            assert len(provider.provider_calls) == 1
            await _end_and_wait(world=world)
        finally:
            release.write_text("go", encoding="utf-8")


# ---------------------------------------------------------------------------
# A5
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("parent_streaming", [True, False], ids=["parent-streaming", "parent-idle"])
async def test_interrupt_never_reaches_the_parent(tmp_path: Path, parent_streaming: bool) -> None:
    """A5: Ctrl+C in an idle sidebar shows a hint; the parent keeps streaming and Slo does not quit."""
    parent_release: asyncio.Event = asyncio.Event()
    parent_model = SwitchableModel(responses=[say(text="parent done")], first_call_release=parent_release)
    sidebar_model = model(responses=[say(text="Hello.")])
    models = [parent_model, sidebar_model] if parent_streaming else [sidebar_model]
    async with sidebar_world(tmp_path=tmp_path, models=models) as world:
        try:
            if parent_streaming:
                await world.submit(line="parent question")
                await world.wait(
                    description="parent held", predicate=lambda: len(parent_model.provider_calls) == 1
                )
            screen = await open_sidebar(world=world)
            await world.wait(
                description="answer painted", predicate=lambda: "Hello." in painted(screen=screen)
            )
            await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
            await world.pilot.press("ctrl+c")
            await world.wait(
                description="idle hint", predicate=lambda: "Press Esc to end the sidebar." in world.notices()
            )
            assert world.app.is_running
            assert world.progress_screen() is screen
            assert not parent_release.is_set()
            assert "(aborting" not in "\n".join(text for text in world.notices())
        finally:
            parent_release.set()
        if parent_streaming:
            await world.wait(
                description="parent turn done",
                predicate=lambda: world.completed_runs(session_id=PRIMARY_ID) == 1,
            )
            assert "run_aborted" not in [
                str(event["kind"]) for event in world.sidebar_events(sidebar_id=PRIMARY_ID)
            ]
        await _end_and_wait(world=world)


# ---------------------------------------------------------------------------
# A6
# ---------------------------------------------------------------------------


async def test_escape_ends_an_idle_sidebar(tmp_path: Path) -> None:
    """A6: Escape on an idle sidebar ends it and the parent prompt has focus."""
    from src.tui.components.prompt_input.component import PromptInputComponent

    provider = model(responses=[say(text="Hello.")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="answer painted", predicate=lambda: "Hello." in painted(screen=screen))
        await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        await _end_and_wait(world=world)
        assert isinstance(world.app.focused, PromptInputComponent)


async def test_footer_hint_follows_the_phase(tmp_path: Path) -> None:
    """The key hint says what Enter and Escape do now, at every width."""
    started, release = tmp_path / "started", tmp_path / "release"
    command: str = _held_command(started=started, release=release)
    provider = model(responses=[call(name="bash", args={"command": command}), say(text="Done.")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider], size=(60, 24)) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="command running", predicate=started.exists)
            await world.wait(
                description="running hint",
                predicate=lambda: "Enter steer · Esc stop turn" in painted(screen=screen),
            )
        finally:
            release.write_text("go", encoding="utf-8")
        await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        await world.wait(
            description="idle hint", predicate=lambda: "Enter ask · Esc end sidebar" in painted(screen=screen)
        )
        assert screen.query_one("#end-sidebar", Button).display
        await _end_and_wait(world=world)


# ---------------------------------------------------------------------------
# A7
# ---------------------------------------------------------------------------


async def test_message_at_turn_end_runs_once(tmp_path: Path) -> None:
    """A7: a message arriving as the turn ends runs once; one arriving while idle starts one turn."""
    gate: asyncio.Event = asyncio.Event()
    provider = SwitchableModel(
        responses=[say(text="First answer."), say(text="Second answer."), say(text="Third answer.")],
        first_call_release=gate,
    )
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="model reached", predicate=lambda: len(provider.provider_calls) == 1)
            await ask(world=world, screen=screen, text="late message")
        finally:
            gate.set()
        seen: list[str] = []

        def second_answer_shown() -> bool:
            """Record the phase while the message is queued; a finished second turn may read ready."""
            if len(provider.provider_calls) < 2:
                seen.append(str(screen.sidebar_phase))
            return "Second answer." in painted(screen=screen)

        await world.wait(description="second answer", predicate=second_answer_shown)
        assert "ready" not in seen, f"the sidebar looked idle while a message was queued: {seen}"
        await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        assert len(provider.provider_calls) == 2
        assert len(_history_mentions(world=world, text="late message")) == 1
        assert [row for row in queue_rows(world=world)] == []
        await ask(world=world, screen=screen, text="idle message")
        await world.wait(
            description="third answer", predicate=lambda: "Third answer." in painted(screen=screen)
        )
        await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        assert len(provider.provider_calls) == 3
        assert _history_mentions(world=world, text="idle message") == ["user_message"]
        await _end_and_wait(world=world)


# ---------------------------------------------------------------------------
# Messages and reports around a stop
# ---------------------------------------------------------------------------


async def _send_report(*, world: SidebarWorld, text: str, message_type: str = "prompt") -> ChannelMessageDAO:
    """Queue one row for the sidebar from a sender that is not its operator, as a workflow does."""
    gateway: ChannelGateway = world.app._channel_gateway  # type: ignore[assignment]
    channel: ChannelDAO = await gateway.register_channel(kind="tui", name="reporter@testhost")
    reporter: ParticipantDAO = await gateway.register_user(channel_id=channel.id, name="workflow wf-1")
    return await gateway.send(
        new=NewMessageDAO(
            sender_id=reporter.id,
            recipient_id=channel_participant_id_for_session(session_id=sidebar_id_of(world=world)),
            message_contents=text,
            channel_id=channel.id,
            message_type=message_type,  # type: ignore[arg-type]
        )
    )


async def test_a_message_typed_while_stopping_runs_once_as_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enter while a turn stops never joins the dying turn, returns to the editor or looks idle."""
    gate: asyncio.Event = asyncio.Event()
    provider = SwitchableModel(responses=[say(text="One."), say(text="Two.")], first_call_release=gate)
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="model reached", predicate=lambda: len(provider.provider_calls) == 1)
            # The sidebar hands the view every phase change at once; keeping each one until the
            # next turn reaches the model observes the whole stop, with no gap a poll could miss.
            pushed: list[str] = []
            show_state = screen.apply_sidebar_state

            def record_state(*, phase: SidebarPhase, waiting_messages: int, serial: int) -> None:
                """Keep every phase pushed before the next turn's model call, then show it as usual."""
                if len(provider.provider_calls) < 2:
                    pushed.append(str(phase))
                show_state(phase=phase, waiting_messages=waiting_messages, serial=serial)

            monkeypatch.setattr(screen, "apply_sidebar_state", record_state)
            screen.post_message(SessionProgressScreen.SidebarTurnStopRequested(screen=screen, key=screen.key))
            screen.post_message(
                SessionProgressScreen.SidebarPromptSubmitted(
                    screen=screen, key=screen.key, text="typed while stopping"
                )
            )
            await world.wait(
                description="next turn called", predicate=lambda: len(provider.provider_calls) == 2
            )
            assert "stopping" in pushed, pushed
            assert "ready" not in pushed, f"the sidebar looked idle while a message was queued: {pushed}"
            assert pushed[-1] == "answering", pushed
        finally:
            gate.set()
        await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        assert len(provider.provider_calls) == 2
        assert _history_mentions(world=world, text="typed while stopping") == ["user_message"]
        assert screen.query_one("#sidebar-editor").text == ""  # type: ignore[attr-defined]
        await _end_and_wait(world=world)


@pytest.mark.parametrize("arrives", ["before-the-stop", "while-stopping"])
async def test_a_report_survives_a_stop(tmp_path: Path, arrives: str) -> None:
    """Stopping returns only the operator's text; a waiting report then runs exactly once."""
    started, release = tmp_path / "started", tmp_path / "release"
    command: str = _held_command(started=started, release=release)
    provider = model(responses=[call(name="bash", args={"command": command}), say(text="Report read.")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="command running", predicate=started.exists)
            if arrives == "before-the-stop":
                await _send_report(world=world, text="REPORT-MARK")
            await ask(world=world, screen=screen, text="my message")
            await world.wait(
                description="message waiting shown",
                predicate=lambda: "1 message waiting" in painted(screen=screen),
            )
            await world.pilot.press("escape")
            if arrives == "while-stopping":
                assert _phase_is(screen=screen, phase="stopping")
                await _send_report(world=world, text="REPORT-MARK")
            await world.wait(
                description="report answered", predicate=lambda: "Report read." in painted(screen=screen)
            )
        finally:
            release.write_text("go", encoding="utf-8")
        await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        assert screen.query_one("#sidebar-editor").text == "my message"  # type: ignore[attr-defined]
        assert len(provider.provider_calls) == 2
        assert _history_mentions(world=world, text="REPORT-MARK") == ["user_message"]
        assert _history_mentions(world=world, text="my message") == []
        await _end_and_wait(world=world)


async def test_a_report_behind_a_steered_message_runs_once_as_its_own_turn(tmp_path: Path) -> None:
    """The steered message joins the running turn; the report queued beside it starts the next one."""
    started, release = tmp_path / "started", tmp_path / "release"
    command: str = _held_command(started=started, release=release)
    provider = model(
        responses=[
            call(name="bash", args={"command": command}),
            say(text="Steered."),
            say(text="Report read."),
        ]
    )
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="command running", predicate=started.exists)
            await _send_report(world=world, text="REPORT-MARK")
            await ask(world=world, screen=screen, text="steer me")
            await world.wait(
                description="message waiting shown",
                predicate=lambda: "1 message waiting" in painted(screen=screen),
            )
        finally:
            release.write_text("go", encoding="utf-8")
        await world.wait(description="both turns finished", predicate=lambda: completed(world=world) == 2)
        await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        assert len(provider.provider_calls) == 3
        assert _history_mentions(world=world, text="steer me") == ["steering_message"]
        assert _history_mentions(world=world, text="REPORT-MARK") == ["user_message"]
        await _end_and_wait(world=world)


class HeldMessageGateway(ChannelGateway):
    """Real gateway that stores the message ``HELD`` only once it is released."""

    HELD: str = "held message"

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Start holding."""
        super().__init__(repository=repository)
        self.release: asyncio.Event = asyncio.Event()

    async def send(self, *, new: NewMessageDAO) -> ChannelMessageDAO:
        """Wait for the release before storing the held message; store any other at once."""
        if new.message_contents == self.HELD:
            await self.release.wait()
        return await super().send(new=new)


async def _held_message_gateway(*, tmp_path: Path) -> HeldMessageGateway:
    """Open a holding gateway on the world's queue database."""
    repository: ChannelRepository = ChannelRepository(db_path=tmp_path / "channels.db")
    await repository.open()
    return HeldMessageGateway(repository=repository)


async def test_a_note_never_counts_as_the_waiting_message(tmp_path: Path) -> None:
    """A workflow note the agent takes leaves the operator's own waiting message counted."""
    first, second = tmp_path / "first", tmp_path / "second"
    release_first, release_second = tmp_path / "release-first", tmp_path / "release-second"
    provider = model(
        responses=[
            call(name="bash", args={"command": _held_command(started=first, release=release_first)}),
            call(name="bash", args={"command": _held_command(started=second, release=release_second)}),
            say(text="Done."),
            say(text="Done again."),
        ]
    )
    gateway: HeldMessageGateway = await _held_message_gateway(tmp_path=tmp_path)
    async with sidebar_world(tmp_path=tmp_path, models=[provider], channel_gateway=gateway) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="first command", predicate=first.exists)
            await _send_report(world=world, text="[workflow wf-1] started", message_type="note")
            await ask(world=world, screen=screen, text=HeldMessageGateway.HELD)
            release_first.write_text("go", encoding="utf-8")
            await world.wait(description="second command", predicate=second.exists)
            assert any("[workflow wf-1] started" in text for text in provider.provider_calls[1])
            assert "1 message waiting" in painted(screen=screen)
        finally:
            gateway.release.set()
            release_first.write_text("go", encoding="utf-8")
            release_second.write_text("go", encoding="utf-8")
        await _end_and_wait(world=world)
        assert len(_history_mentions(world=world, text=HeldMessageGateway.HELD)) == 1


async def test_a_second_message_counts_as_waiting_when_the_first_turn_begins(tmp_path: Path) -> None:
    """Two quick messages from idle: the first starts a turn and the second stays shown as waiting."""
    started, release = tmp_path / "started", tmp_path / "release"
    command: str = _held_command(started=started, release=release)
    provider = model(
        responses=[
            say(text="Hello."),
            call(name="bash", args={"command": command}),
            say(text="Read."),
            say(text="Read again."),
        ]
    )
    gateway: HeldMessageGateway = await _held_message_gateway(tmp_path=tmp_path)
    async with sidebar_world(tmp_path=tmp_path, models=[provider], channel_gateway=gateway) as world:
        try:
            screen = await open_sidebar(world=world)
            await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
            for text in ("first message", HeldMessageGateway.HELD):
                screen.post_message(
                    SessionProgressScreen.SidebarPromptSubmitted(screen=screen, key=screen.key, text=text)
                )
            await world.wait(description="command running", predicate=started.exists)
            assert "1 message waiting" in painted(screen=screen)
        finally:
            gateway.release.set()
            release.write_text("go", encoding="utf-8")
        await _end_and_wait(world=world)
        assert len(_history_mentions(world=world, text="first message")) == 1
        assert len(_history_mentions(world=world, text=HeldMessageGateway.HELD)) == 1


class RefusingSendGateway(ChannelGateway):
    """Real gateway whose sends fail while ``refusing`` is set."""

    refusing: bool = False

    async def send(self, *, new: NewMessageDAO) -> ChannelMessageDAO:
        """Refuse, or store the row as usual."""
        if self.refusing:
            raise OSError("the queue is unavailable")
        return await super().send(new=new)


async def test_an_unsent_message_returns_to_the_editor(tmp_path: Path) -> None:
    """A message the queue refused is not lost, and the sidebar is ready for another try."""
    repository: ChannelRepository = ChannelRepository(db_path=tmp_path / "channels.db")
    await repository.open()
    gateway: RefusingSendGateway = RefusingSendGateway(repository=repository)
    provider = model(responses=[say(text="Hello."), say(text="unused")])
    async with sidebar_world(tmp_path=tmp_path, models=[provider], channel_gateway=gateway) as world:
        screen = await open_sidebar(world=world)
        await world.wait(description="ready", predicate=lambda: _phase_is(screen=screen, phase="ready"))
        gateway.refusing = True
        await ask(world=world, screen=screen, text="keep me")
        editor = screen.query_one("#sidebar-editor")
        await world.wait(
            description="refused and ready again",
            predicate=lambda: bool(world.notices()) and _phase_is(screen=screen, phase="ready"),
        )
        assert editor.text == "keep me"  # type: ignore[attr-defined]
        await _end_and_wait(world=world)


class _SilentSession:
    """Session double whose turn never yields a first event."""

    def __init__(self) -> None:
        """Report nothing until a turn is entered."""
        self.entered: asyncio.Event = asyncio.Event()

    async def invoke(self, *, text: str, channel_message_id: UUID) -> AsyncIterator[AgentStreamEventDAO]:
        """Hang before the first event, as a long preparation does."""
        self.entered.set()
        await asyncio.Event().wait()
        yield AgentStreamEventDAO(kind="run_completed")


class _QuietPresenter:
    """Presenter double that shows nothing."""

    async def begin_turn(self, *, text: str) -> None:
        """Ignore the start."""

    async def present_event(self, *, event: AgentStreamEventDAO) -> None:
        """Ignore the event."""

    async def end_turn(self, *, outcome: TurnOutcomeDAO, failure_already_shown: bool) -> None:
        """Ignore the end."""


async def test_a_turn_cancelled_before_its_first_event_is_not_run_again() -> None:
    """The stopped prompt is accepted, so resuming the queue does not start it a second time."""
    session: _SilentSession = _SilentSession()
    accepted: list[bool] = []

    async def accept() -> None:
        """Record the acceptance."""
        accepted.append(True)

    message: ChannelMessageDAO = ChannelMessageDAO(
        id=uuid4(),
        message_index=1,
        sender_id=uuid4(),
        sender_name="operator",
        recipient_id=uuid4(),
        recipient_name="sidebar",
        message_type="prompt",
        message_contents="slow start",
        sent_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
        agent_session_id=uuid4(),
        accepted_at=None,
        forced_at=None,
        in_reply_to_id=None,
        channel_id=None,
        cancelled_at=None,
        cancel_reason=None,
        coalesce_key=None,
    )
    runner: SidebarTurnRunner = SidebarTurnRunner(session=session, presenter=_QuietPresenter())  # type: ignore[arg-type]
    turn: asyncio.Task[TurnOutcomeDAO] = asyncio.create_task(runner.run(message=message, on_started=accept))
    await asyncio.wait_for(session.entered.wait(), timeout=10.0)
    turn.cancel()
    assert (await turn).status == "aborted"
    assert accepted == [True]
