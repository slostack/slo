"""Journeys for ``ChannelCommandRunner`` behind a real ``ChannelPoller`` (113.a.2.6 §4, §9).

Real ``channels.db``, real ``SloAgentSession`` over a real filesystem history store. The only
injected seams are the turn runner (a recording stub that never reaches a model, as the poller
tests do) and the editor launcher's terminal. Nothing is patched.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Optional
from uuid import UUID, uuid4

import pytest
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGenerationChunk

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.channel_delivery.command_runner import ChannelCommandRunner
from src.agents.slo_agent.channel_delivery.poller import ChannelPoller
from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
from src.agents.slo_agent.history.dao import SessionHistoryEventDAO, SessionHistoryMetadataDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.session_host.runner import HostTurnRunner
from src.agents.slo_agent.sessions.dao import ManualCompactionResultDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.dao import ChannelDAO, ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.tui.editor_launcher import EditorLauncher

WAIT_SECONDS: float = 10.0


class HeldTurnRunner:
    """TurnRunner stub: every run is accepted, recorded, and held until released."""

    def __init__(self, *, release: asyncio.Event) -> None:
        """Bind the event that ends held runs."""
        self._release: asyncio.Event = release
        self.ran: list[UUID] = []

    async def run(
        self, *, message: ChannelMessageDAO, on_started: Callable[[], Awaitable[None]]
    ) -> TurnOutcomeDAO:
        """Record the row, accept it, wait for the release, then complete."""
        self.ran.append(message.id)
        await on_started()
        await self._release.wait()
        return TurnOutcomeDAO(status="completed", final_text=f"done:{message.message_contents}")


class RecordingEditorTerminal:
    """Editor terminal seam recording the argv the launcher submitted."""

    def __init__(self) -> None:
        """Start with nothing submitted."""
        self.submitted: list[tuple[str, ...]] = []

    async def submit(self, *, argv: tuple[str, ...], session: SloAgentSession) -> str:
        """Record the argv and report a submission."""
        self.submitted.append(argv)
        return "Editor command submitted."


class CompactionFailsSession(SloAgentSession):
    """Real session whose manual compaction raises, to prove a failing command is a record."""

    async def compact_context(self) -> ManualCompactionResultDAO:  # type: ignore[override]
        """Fail as a broken provider would.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("compaction exploded")


class Journey:
    """One poller, its gateway, session and the participants a desktop journey needs."""

    def __init__(
        self,
        *,
        gateway: ChannelGateway,
        session: SloAgentSession,
        poller: ChannelPoller,
        runner: HeldTurnRunner,
        release: asyncio.Event,
        channel: ChannelDAO,
        user: ParticipantDAO,
        agent: ParticipantDAO,
        editor_terminal: RecordingEditorTerminal,
    ) -> None:
        """Bind the collaborators."""
        self.gateway: ChannelGateway = gateway
        self.session: SloAgentSession = session
        self.poller: ChannelPoller = poller
        self.runner: HeldTurnRunner = runner
        self.release: asyncio.Event = release
        self.channel: ChannelDAO = channel
        self.user: ParticipantDAO = user
        self.agent: ParticipantDAO = agent
        self.editor_terminal: RecordingEditorTerminal = editor_terminal

    async def send(self, *, text: str) -> ChannelMessageDAO:
        """Send one operator prompt row."""
        return await self.gateway.send(
            new=NewMessageDAO(
                sender_id=self.user.id,
                recipient_id=self.agent.id,
                message_contents=text,
                channel_id=self.channel.id,
            )
        )

    async def reply_to(self, *, request: ChannelMessageDAO) -> ChannelMessageDAO:
        """Wait for the one reply row that answers ``request``."""
        async with asyncio.timeout(WAIT_SECONDS):
            while True:
                replies: list[ChannelMessageDAO] = [
                    row
                    for row in await self.gateway.list_pending_inbound_messages(recipient_id=self.user.id)
                    if row.in_reply_to_id == request.id
                ]
                if replies:
                    return replies[0]
                await asyncio.sleep(0.02)

    async def command_events(self) -> list[SessionHistoryEventDAO]:
        """Return every ``slash_command`` history event, oldest first."""
        events: list[SessionHistoryEventDAO] = await self.session.history_store.load_events(  # type: ignore[union-attr]
            session_id=self.session.session_id
        )
        return [event for event in events if event.kind == "slash_command"]

    async def events_of_kind(self, *, kind: str) -> list[SessionHistoryEventDAO]:
        """Return every history event of ``kind``, oldest first."""
        events: list[SessionHistoryEventDAO] = await self.session.history_store.load_events(  # type: ignore[union-attr]
            session_id=self.session.session_id
        )
        return [event for event in events if event.kind == kind]

    async def stop(self) -> None:
        """Release held runs, stop the poller and close the gateway."""
        self.release.set()
        await self.poller.stop(reason="test_done")
        await self.gateway.close()

    async def run_blocking_prompt(self) -> ChannelMessageDAO:
        """Send a prompt and wait until the held runner is inside it."""
        row: ChannelMessageDAO = await self.send(text="long prompt")
        async with asyncio.timeout(WAIT_SECONDS):
            while row.id not in self.runner.ran:
                await asyncio.sleep(0.01)
        return row


async def _wait_until(*, predicate: Callable[[], bool]) -> None:
    """Poll until the predicate holds, failing after ``WAIT_SECONDS``."""
    async with asyncio.timeout(WAIT_SECONDS):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.fixture
async def journey(tmp_path: Path) -> AsyncIterator[Journey]:
    """Start a poller with a command runner over real SQLite, history and session; stop it after."""
    started: Journey = await _start_journey(tmp_path=tmp_path, session_type=SloAgentSession)
    yield started
    await started.stop()


QueueSeeder = Callable[
    [ChannelGateway, SloAgentSession, ParticipantDAO, ParticipantDAO, ChannelDAO], Awaitable[None]
]
"""Writes rows or history before the poller starts: (gateway, session, user, agent, channel)."""


async def _start_journey(
    *,
    tmp_path: Path,
    session_type: type[SloAgentSession],
    llm: Optional[FauxChatModel] = None,
    use_session_runner: bool = False,
    seed_before_start: Optional[QueueSeeder] = None,
) -> Journey:
    """Build and start every collaborator of one journey.

    ``use_session_runner`` runs prompts through the real ``HostTurnRunner`` over ``llm``
    instead of the held stub; ``seed_before_start`` fills the queue a crashed owner left.
    """
    project: Path = tmp_path / "project"
    project.mkdir()
    repository: ChannelRepository = ChannelRepository(db_path=tmp_path / "channels.db")
    await repository.open()
    gateway: ChannelGateway = ChannelGateway(repository=repository)
    session_id: UUID = uuid4()
    session: SloAgentSession = session_type(
        agent=SloAgent(
            llm=llm if llm is not None else FauxChatModel(responses=[AIMessage(content="unused")]),
            cwd=str(project),
            tools=[],
        ),
        workdir=project,
        session_id=str(session_id),
        history_store=FilesystemSessionHistoryStore(root=tmp_path / "history"),
        enable_history=True,
    )
    channel: ChannelDAO = await gateway.register_channel(kind="desktop", name="desktop@test")
    user: ParticipantDAO = await gateway.register_user(channel_id=channel.id, name="tester (desktop)")
    agent: ParticipantDAO = await gateway.register_agent(session_id=session_id, name="slo test")
    release: asyncio.Event = asyncio.Event()
    runner: HeldTurnRunner = HeldTurnRunner(release=release)
    editor_terminal: RecordingEditorTerminal = RecordingEditorTerminal()
    if seed_before_start is not None:
        await seed_before_start(gateway, session, user, agent, channel)
    poller: ChannelPoller = await session.start_channel_delivery(
        gateway=gateway,
        runner=HostTurnRunner(session=session) if use_session_runner else runner,
        interval=0.02,
        handle_slash_commands=True,
        editor_launcher=EditorLauncher(
            terminal=editor_terminal,
            executable_lookup=lambda *, cmd: f"/bin/{cmd}",
        ),
    )
    created: Journey = Journey(
        gateway=gateway,
        session=session,
        poller=poller,
        runner=runner,
        release=release,
        channel=channel,
        user=user,
        agent=agent,
        editor_terminal=editor_terminal,
    )
    return created


class TestCommandRows:
    async def test_help_row_is_answered_without_reaching_the_model(self, journey: Journey) -> None:
        """A9/A7: an immediate command yields a record and a reply, and no turn runs."""
        request: ChannelMessageDAO = await journey.send(text="/help")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        events: list[SessionHistoryEventDAO] = await journey.command_events()
        assert journey.runner.ran == []
        assert [event.payload.content for event in events] == ["/help"]
        assert events[0].payload.metadata["command_status"] == "completed"
        assert events[0].payload.metadata["channel_message_id"] == str(request.id)
        assert events[0].payload.message == reply.message_contents
        assert "/compact" in reply.message_contents

    async def test_unknown_command_is_a_refused_record_not_a_prompt(self, journey: Journey) -> None:
        """A8: ``/nope`` is refused with the router's text and never sent to the model."""
        request: ChannelMessageDAO = await journey.send(text="/nope")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        events: list[SessionHistoryEventDAO] = await journey.command_events()
        assert journey.runner.ran == []
        assert reply.message_contents == "unknown command: /nope"
        assert events[0].payload.metadata["command_status"] == "refused"

    async def test_bare_slash_is_refused(self, journey: Journey) -> None:
        """§7: ``/`` alone is a refused record."""
        request: ChannelMessageDAO = await journey.send(text="/")

        await journey.reply_to(request=request)

        events: list[SessionHistoryEventDAO] = await journey.command_events()
        assert events[0].payload.metadata["command_status"] == "refused"
        assert journey.runner.ran == []

    async def test_a_failing_command_is_a_failed_record_and_the_poller_survives(self, tmp_path: Path) -> None:
        """§5: an exception inside a command becomes ``failed`` and the poller keeps serving rows."""
        started: Journey = await _start_journey(tmp_path=tmp_path, session_type=CompactionFailsSession)
        try:
            failing: ChannelMessageDAO = await started.send(text="/compact")
            reply: ChannelMessageDAO = await started.reply_to(request=failing)
            follow_up: ChannelMessageDAO = await started.send(text="/help")
            await started.reply_to(request=follow_up)

            events: list[SessionHistoryEventDAO] = await started.command_events()
            assert [event.payload.metadata["command_status"] for event in events] == ["failed", "completed"]
            assert "compaction exploded" in reply.message_contents
        finally:
            await started.stop()


class TestEveryCommandProducesARecord:
    @pytest.mark.parametrize(
        "line",
        ["/cwd", "/context-window", "/plugins", "/preferences", "/workflows", "/help", "/reasoning high"],
    )
    async def test_command_row_yields_one_record_and_one_reply(self, journey: Journey, line: str) -> None:
        """A6/A7: each command (queued ones included) is answered by one record and one reply."""
        request: ChannelMessageDAO = await journey.send(text=line)

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        events: list[SessionHistoryEventDAO] = await journey.command_events()
        assert [event.payload.content for event in events] == [line]
        assert events[0].payload.message == reply.message_contents
        assert journey.runner.ran == []


class TestQueuedCommands:
    async def test_compact_waits_for_the_run_then_completes(self, journey: Journey) -> None:
        """A2: ``/compact`` queued behind a run does not run until the run ends; it is never a prompt."""
        blocker: ChannelMessageDAO = await journey.run_blocking_prompt()
        request: ChannelMessageDAO = await journey.send(text="/compact")
        await asyncio.sleep(0.2)
        assert await journey.command_events() == []

        journey.release.set()
        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        events: list[SessionHistoryEventDAO] = await journey.command_events()
        assert journey.runner.ran == [blocker.id]
        assert reply.message_contents == events[0].payload.message
        assert events[0].payload.metadata["command_status"] == "completed"

    async def test_queued_command_takes_its_place_in_fifo_order(self, journey: Journey) -> None:
        """A queued command runs before a prompt sent after it."""
        await journey.run_blocking_prompt()
        compact: ChannelMessageDAO = await journey.send(text="/compact")
        later: ChannelMessageDAO = await journey.send(text="later prompt")

        journey.release.set()
        await journey.reply_to(request=compact)
        await journey.reply_to(request=later)

        assert later.id in journey.runner.ran
        assert compact.id not in journey.runner.ran
        assert len(await journey.command_events()) == 1

    @pytest.mark.parametrize(
        ("line", "immediate"),
        [
            ("/compact", False),
            ("/model x", False),
            ("/reasoning high", False),
            ("/plugins reload", False),
            ("/plugins", False),
            ("/queue", True),
            ("/abort", True),
            ("/force hi", True),
            ("/quit", True),
            ("/nope", True),
        ],
    )
    async def test_the_command_decides_not_the_caller(
        self, journey: Journey, line: str, immediate: bool
    ) -> None:
        """§4.1: only the named commands queue; aliases resolve first."""
        command_runner: ChannelCommandRunner = ChannelCommandRunner(
            session=journey.session,
            gateway=journey.gateway,
            poller_controls=journey.poller,
            editor_launcher=EditorLauncher(),
            settings_applier=None,
        )
        row: ChannelMessageDAO = _row_with_text(text=line)
        assert await command_runner.is_command(row=row)
        assert command_runner.is_immediate(row=row) is immediate


def _row_with_text(*, text: str) -> ChannelMessageDAO:
    """Build an in-memory prompt row from an unknown sender, who counts as an operator."""
    from datetime import datetime, timezone

    now: datetime = datetime.now(timezone.utc)
    return ChannelMessageDAO(
        id=uuid4(),
        agent_session_id=uuid4(),
        sender_id=uuid4(),
        sender_name="s",
        recipient_id=uuid4(),
        recipient_name="r",
        sent_at=now,
        accepted_at=None,
        message_contents=text,
        created_at=now,
        message_index=1,
        forced_at=None,
        message_type="prompt",
        in_reply_to_id=None,
        channel_id=None,
        cancelled_at=None,
        cancel_reason=None,
        coalesce_key=None,
    )


class TestImmediateCommandsMidRun:
    async def test_queue_listing_is_answered_while_a_run_is_in_flight(self, journey: Journey) -> None:
        """A4: ``/queue`` lists the desktop's queue at once, mid-run."""
        await journey.run_blocking_prompt()
        waiting: ChannelMessageDAO = await journey.send(text="waiting prompt")
        request: ChannelMessageDAO = await journey.send(text="/queue")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        assert "waiting prompt" in reply.message_contents
        assert waiting.id not in journey.runner.ran
        assert journey.poller.busy

    async def test_queue_cancel_cancels_the_selected_pending_prompt(self, journey: Journey) -> None:
        """§4.3: ``/queue cancel 1`` cancels the first pending prompt through the poller."""
        await journey.run_blocking_prompt()
        waiting: ChannelMessageDAO = await journey.send(text="waiting prompt")
        request: ChannelMessageDAO = await journey.send(text="/queue cancel 1")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        stored: Optional[ChannelMessageDAO] = await journey.gateway.find_message(message_id=waiting.id)
        assert stored is not None and stored.cancelled_at is not None
        assert reply.message_contents == "(row 1 cancelled)"

    async def test_queue_cancel_all_cancels_every_pending_prompt(self, journey: Journey) -> None:
        """§4.3: ``/queue cancel all`` cancels all pending prompts and counts them."""
        await journey.run_blocking_prompt()
        first: ChannelMessageDAO = await journey.send(text="one")
        second: ChannelMessageDAO = await journey.send(text="two")
        request: ChannelMessageDAO = await journey.send(text="/queue cancel all")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        for row in (first, second):
            stored: Optional[ChannelMessageDAO] = await journey.gateway.find_message(message_id=row.id)
            assert stored is not None and stored.cancelled_at is not None
        assert reply.message_contents == "(cancelled 2 queued prompt(s))"

    async def test_queue_edit_cancels_the_row_and_returns_its_text_as_the_draft(
        self, journey: Journey
    ) -> None:
        """A4: ``/queue edit 1`` records the cancelled prompt's text as ``restore_draft``."""
        await journey.run_blocking_prompt()
        waiting: ChannelMessageDAO = await journey.send(text="fix the typo")
        request: ChannelMessageDAO = await journey.send(text="/queue edit 1")

        await journey.reply_to(request=request)

        stored: Optional[ChannelMessageDAO] = await journey.gateway.find_message(message_id=waiting.id)
        events: list[SessionHistoryEventDAO] = await journey.command_events()
        assert stored is not None and stored.cancelled_at is not None
        assert events[0].payload.metadata["restore_draft"] == "fix the typo"

    async def test_steer_inserts_a_forced_row_from_the_original_sender(self, journey: Journey) -> None:
        """A5: ``/steer`` mid-run becomes a forced prompt row sent by the same operator."""
        await journey.run_blocking_prompt()
        request: ChannelMessageDAO = await journey.send(text="/steer use pytest -x")

        await journey.reply_to(request=request)

        pending: list[ChannelMessageDAO] = await journey.gateway.list_pending_inbound_messages(
            recipient_id=journey.agent.id
        )
        forced: list[ChannelMessageDAO] = [row for row in pending if row.message_contents == "use pytest -x"]
        assert len(forced) == 1
        assert forced[0].forced_at is not None
        assert forced[0].sender_id == journey.user.id

    async def test_abort_cancels_the_run_in_flight(self, journey: Journey) -> None:
        """A3: ``/abort`` hard-cancels the held run after the grace and answers the command."""
        blocker: ChannelMessageDAO = await journey.run_blocking_prompt()
        request: ChannelMessageDAO = await journey.send(text="/abort")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)
        blocker_reply: ChannelMessageDAO = await journey.reply_to(request=blocker)

        assert reply.message_contents == "(aborting…)"
        assert journey.poller.paused == "aborted"
        assert blocker_reply is not None
        assert not journey.poller.busy


class TestSessionEffects:
    async def test_tree_renders_markdown(self, journey: Journey) -> None:
        """§4.3: ``/tree`` is answered with the Markdown export, whatever format was asked."""
        await journey.session.ensure_history_session()
        request: ChannelMessageDAO = await journey.send(text="/tree")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        assert reply.message_contents.startswith("# Session Tree")

    async def test_rename_renames_the_session(self, journey: Journey) -> None:
        """§4.3: ``/rename`` calls ``session.rename_session``."""
        await journey.session.ensure_history_session()
        request: ChannelMessageDAO = await journey.send(text="/rename desk-session")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        assert journey.session.session_name == "desk-session"
        assert reply.message_contents == "session renamed to desk-session"

    async def test_code_launches_the_editor_and_reports_its_notice(self, journey: Journey) -> None:
        """§4.3: ``/code <path>`` submits the editor argv and the launcher's notice is the result."""
        target: Path = journey.session.workdir / "notes.txt"
        target.write_text("hello", encoding="utf-8")
        request: ChannelMessageDAO = await journey.send(text="/code notes.txt")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        assert [argv[-1] for argv in journey.editor_terminal.submitted] == [str(target.resolve())]
        assert reply.message_contents == "Editor command submitted."

    async def test_diff_returns_a_fenced_diff_block(self, journey: Journey) -> None:
        """§4.3: ``/diff <path>`` returns the HEAD-versus-worktree diff in a ```diff fence."""
        project: Path = journey.session.workdir
        _git(project, "init", "-q")
        (project / "a.txt").write_text("one\n", encoding="utf-8")
        _git(project, "add", "a.txt")
        _git(project, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
        (project / "a.txt").write_text("two\n", encoding="utf-8")
        request: ChannelMessageDAO = await journey.send(text="/diff a.txt")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        assert reply.message_contents.startswith("```diff\n")
        assert "-one" in reply.message_contents and "+two" in reply.message_contents

    async def test_diff_of_a_missing_file_is_a_failed_record(self, journey: Journey) -> None:
        """§4.3: a diff the service refuses is a ``failed`` record carrying its safe message."""
        _git(journey.session.workdir, "init", "-q")
        request: ChannelMessageDAO = await journey.send(text="/diff nothing.txt")

        reply: ChannelMessageDAO = await journey.reply_to(request=request)

        events: list[SessionHistoryEventDAO] = await journey.command_events()
        assert events[0].payload.metadata["command_status"] == "failed"
        assert reply.message_contents == "File not found in HEAD or worktree."


def _git(folder: Path, *arguments: str) -> None:
    """Run one real git command in ``folder``."""
    subprocess.run(["git", *arguments], cwd=folder, check=True, capture_output=True)


class StallingChatModel(FauxChatModel):
    """Real faux model whose stream starts, then stalls until the run is cancelled."""

    async def _astream(  # type: ignore[override]
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """Yield one chunk so the turn starts, then wait forever."""
        yield ChatGenerationChunk(message=AIMessageChunk(content="thinking"))
        await asyncio.Event().wait()


class SlowRenameSession(SloAgentSession):
    """Real session whose rename waits for a gate, to observe a command while it runs."""

    rename_gate: asyncio.Event
    rename_started: asyncio.Event

    async def rename_session(self, *, session_name: str) -> SessionHistoryMetadataDAO:
        """Announce the rename, wait for the gate, then rename for real."""
        self.rename_started.set()
        await self.rename_gate.wait()
        return await super().rename_session(session_name=session_name)


class TestCommandSenders:
    async def test_a_slash_prompt_from_an_agent_reaches_the_model(self, journey: Journey) -> None:
        """Only operators type commands: an agent's ``/`` prompt is model input."""
        peer: ParticipantDAO = await journey.gateway.register_agent(session_id=uuid4(), name="peer agent")
        row: ChannelMessageDAO = await journey.gateway.send(
            new=NewMessageDAO(
                sender_id=peer.id,
                recipient_id=journey.agent.id,
                message_contents="/help is not a command from me",
                channel_id=journey.channel.id,
            )
        )

        await _wait_until(predicate=lambda: row.id in journey.runner.ran)

        assert await journey.command_events() == []


class TestCrashRecovery:
    async def test_a_recorded_command_left_pending_is_accepted_and_never_rerun(self, tmp_path: Path) -> None:
        """A command recorded before a crash is accepted on start; no second record, no pause."""
        seeded: list[ChannelMessageDAO] = []

        async def seed(
            gateway: ChannelGateway,
            session: SloAgentSession,
            user: ParticipantDAO,
            agent: ParticipantDAO,
            channel: ChannelDAO,
        ) -> None:
            row: ChannelMessageDAO = await gateway.send(
                new=NewMessageDAO(
                    sender_id=user.id, recipient_id=agent.id, message_contents="/help", channel_id=channel.id
                )
            )
            await session.record_slash_command(
                command_line="/help",
                result_text="help text",
                status="completed",
                channel_message_id=str(row.id),
            )
            seeded.append(row)

        started: Journey = await _start_journey(
            tmp_path=tmp_path, session_type=SloAgentSession, seed_before_start=seed
        )
        try:
            stored: Optional[ChannelMessageDAO] = await started.gateway.find_message(message_id=seeded[0].id)
            await asyncio.sleep(0.2)

            assert stored is not None and stored.accepted_at is not None
            assert len(await started.command_events()) == 1
            assert started.poller.paused is None
        finally:
            await started.stop()

    async def test_an_unrecorded_command_left_pending_runs_on_start_without_a_pause(
        self, tmp_path: Path
    ) -> None:
        """A command that never got its record runs on start and does not pause the queue."""
        seeded: list[ChannelMessageDAO] = []

        async def seed(
            gateway: ChannelGateway,
            session: SloAgentSession,
            user: ParticipantDAO,
            agent: ParticipantDAO,
            channel: ChannelDAO,
        ) -> None:
            seeded.append(
                await gateway.send(
                    new=NewMessageDAO(
                        sender_id=user.id,
                        recipient_id=agent.id,
                        message_contents="/help",
                        channel_id=channel.id,
                    )
                )
            )

        started: Journey = await _start_journey(
            tmp_path=tmp_path, session_type=SloAgentSession, seed_before_start=seed
        )
        try:
            await started.reply_to(request=seeded[0])

            assert len(await started.command_events()) == 1
            assert started.poller.paused is None
        finally:
            await started.stop()

    async def test_a_running_command_stays_unaccepted_and_off_the_queue_until_recorded(
        self, tmp_path: Path
    ) -> None:
        """The record is the commit point: until it is written the row is pending but not queued."""
        started: Journey = await _start_journey(tmp_path=tmp_path, session_type=SlowRenameSession)
        session: SlowRenameSession = started.session  # type: ignore[assignment]
        session.rename_gate = asyncio.Event()
        session.rename_started = asyncio.Event()
        try:
            await session.ensure_history_session()
            request: ChannelMessageDAO = await started.send(text="/rename later-name")
            async with asyncio.timeout(WAIT_SECONDS):
                await session.rename_started.wait()

            stored: Optional[ChannelMessageDAO] = await started.gateway.find_message(message_id=request.id)
            assert stored is not None and stored.accepted_at is None
            assert await started.poller.pending_prompts() == []
            assert not await started.poller.cancel_queued(message_id=request.id)

            session.rename_gate.set()
            await started.reply_to(request=request)
            async with asyncio.timeout(WAIT_SECONDS):
                while (await started.gateway.find_message(message_id=request.id)).accepted_at is None:  # type: ignore[union-attr]
                    await asyncio.sleep(0.02)
            assert len(await started.command_events()) == 1
        finally:
            session.rename_gate.set()
            await started.stop()


class TestAbortReachesHistory:
    async def test_abort_ends_a_real_run_with_run_aborted_in_history(self, tmp_path: Path) -> None:
        """A3: ``/abort`` mid-run ends the real turn; history holds ``run_aborted``."""
        started: Journey = await _start_journey(
            tmp_path=tmp_path,
            session_type=SloAgentSession,
            llm=StallingChatModel(responses=[AIMessage(content="never")]),
            use_session_runner=True,
        )
        try:
            prompt: ChannelMessageDAO = await started.send(text="long work")
            await _wait_until(predicate=lambda: started.session.is_running)
            request: ChannelMessageDAO = await started.send(text="/abort")

            await started.reply_to(request=request)
            await started.reply_to(request=prompt)

            events: list[SessionHistoryEventDAO] = await started.session.history_store.load_events(  # type: ignore[union-attr]
                session_id=started.session.session_id
            )
            assert "run_aborted" in [event.kind for event in events]
            assert started.poller.paused == "aborted"
        finally:
            await started.stop()


class TestCommandStartEvent:
    """113.a.2.7 §3 / A2: every session command writes one start before its one record."""

    @pytest.mark.parametrize("line", ["/help", "/nope", "/reasoning high"])
    async def test_one_start_precedes_the_one_record(self, journey: Journey, line: str) -> None:
        """Immediate, refused and queued commands each write a start, then a record, once."""
        request: ChannelMessageDAO = await journey.send(text=line)
        await journey.reply_to(request=request)

        (start,) = await journey.events_of_kind(kind="slash_command_started")
        (record,) = await journey.command_events()

        assert start.payload.content == line
        assert start.payload.metadata["channel_message_id"] == str(request.id)
        assert start.turn_id != record.turn_id
        assert start.sequence < record.sequence

    async def test_the_start_is_visible_while_the_command_still_runs(self, tmp_path: Path) -> None:
        """The start is persisted before dispatch, so a long command shows as running without a record."""
        started: Journey = await _start_journey(tmp_path=tmp_path, session_type=SlowRenameSession)
        session: SlowRenameSession = started.session  # type: ignore[assignment]
        session.rename_gate = asyncio.Event()
        session.rename_started = asyncio.Event()
        try:
            request: ChannelMessageDAO = await started.send(text="/rename later-name")
            async with asyncio.timeout(WAIT_SECONDS):
                await session.rename_started.wait()

            (start,) = await started.events_of_kind(kind="slash_command_started")
            assert start.payload.metadata["channel_message_id"] == str(request.id)
            assert await started.command_events() == []
        finally:
            session.rename_gate.set()
            await started.stop()

    async def test_a_rerun_after_a_crash_writes_no_second_start(self, tmp_path: Path) -> None:
        """Start without a record: the command runs again, one start in total, one record."""
        seeded: list[ChannelMessageDAO] = []

        async def seed(
            gateway: ChannelGateway,
            session: SloAgentSession,
            user: ParticipantDAO,
            agent: ParticipantDAO,
            channel: ChannelDAO,
        ) -> None:
            row: ChannelMessageDAO = await gateway.send(
                new=NewMessageDAO(
                    sender_id=user.id, recipient_id=agent.id, message_contents="/help", channel_id=channel.id
                )
            )
            await session.record_slash_command_started(command_line="/help", channel_message_id=str(row.id))
            seeded.append(row)

        started: Journey = await _start_journey(
            tmp_path=tmp_path, session_type=SloAgentSession, seed_before_start=seed
        )
        try:
            await started.reply_to(request=seeded[0])

            assert len(await started.events_of_kind(kind="slash_command_started")) == 1
            assert len(await started.command_events()) == 1
        finally:
            await started.stop()


class GatedCompactionSession(SloAgentSession):
    """Real session whose manual compaction waits forever, to cancel a queued command mid-run."""

    compaction_started: asyncio.Event

    async def compact_context(self) -> ManualCompactionResultDAO:  # type: ignore[override]
        """Announce the compaction, then wait until the command is cancelled."""
        self.compaction_started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class TestCancelledCommandIsRecorded:
    """113.a.2.7 §3: a start never stays without a record when the owner cancels the command."""

    async def test_a_queued_command_cancelled_mid_run_is_a_failed_record_and_is_not_rerun(
        self, tmp_path: Path
    ) -> None:
        """Hard cancel (``/abort`` escalation, host shutdown): failed record, row accepted, poller paused."""
        started: Journey = await _start_journey(tmp_path=tmp_path, session_type=GatedCompactionSession)
        session: GatedCompactionSession = started.session  # type: ignore[assignment]
        session.compaction_started = asyncio.Event()
        try:
            request: ChannelMessageDAO = await started.send(text="/compact")
            async with asyncio.timeout(WAIT_SECONDS):
                await session.compaction_started.wait()

            assert started.poller.cancel_current()
            await _wait_until(predicate=lambda: started.poller.paused == "aborted")

            assert len(await started.events_of_kind(kind="slash_command_started")) == 1
            (record,) = await started.command_events()
            assert record.payload.metadata["channel_message_id"] == str(request.id)
            assert record.payload.metadata["command_status"] == "failed"
            stored: Optional[ChannelMessageDAO] = await started.gateway.find_message(message_id=request.id)
            assert stored is not None and stored.accepted_at is not None
            assert await started.poller.pending_prompts() == []
        finally:
            await started.stop()

    async def test_an_immediate_command_cancelled_by_stop_is_a_failed_record(self, tmp_path: Path) -> None:
        """Stopping the owner mid-command leaves a record, so the chat does not show it running forever."""
        started: Journey = await _start_journey(tmp_path=tmp_path, session_type=SlowRenameSession)
        session: SlowRenameSession = started.session  # type: ignore[assignment]
        session.rename_gate = asyncio.Event()
        session.rename_started = asyncio.Event()
        try:
            request: ChannelMessageDAO = await started.send(text="/rename later-name")
            async with asyncio.timeout(WAIT_SECONDS):
                await session.rename_started.wait()

            await started.poller.stop(reason="test_done")

            assert len(await started.events_of_kind(kind="slash_command_started")) == 1
            (record,) = await started.command_events()
            assert record.payload.metadata["channel_message_id"] == str(request.id)
            assert record.payload.metadata["command_status"] == "failed"
        finally:
            await started.gateway.close()
