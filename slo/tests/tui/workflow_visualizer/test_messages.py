"""Journeys of a message from the visualizer's dialog to an agent and back (spec 124.a.4 §8.1).

The visualizer opens the real SQLite queue itself. The test plays the agent, and reads
results back, through a second gateway on the same file, as another process would.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Optional
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from textual.pilot import Pilot
from textual.widgets import Input

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.channels.dao import ChannelMessageDAO, NewMessageDAO, ParticipantDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.tui.app import SloTUI
from src.tui.components.agent_composer.component import (
    AGENT_FINISHED_NOTICE,
    QUEUE_UNAVAILABLE_NOTICE,
    SEND_FAILED_NOTICE,
)
from src.tui.components.prompt_input.component import PromptInputComponent
from src.tui.workflow_visualizer.app import WorkflowVisualizerApp
from tests.tui._scroll_settle import pump_until
from tests.tui.test_channel_adapter import _build_session, _transcript_lines
from tests.tui.workflow_history_files import PARENT_SESSION_ID, WorkflowHistoryFiles
from tests.tui.workflow_visualizer.test_channel import observer  # noqa: F401 — shared fixture
from tests.tui.workflow_visualizer.test_dialog import (
    DIALOG_SIZE,
    build_app,
    queue_path,
    wait_for_dialog,
    wait_for_dialog_text,
    wait_for_list_focus,
    write_two_agents,
)
from tests.tui.workflow_visualizer.test_main_view import (
    _spoken,
    _wait_for_pane,
    _wait_for_sessions,
    history_files,  # noqa: F401 — pytest finds the shared fixture through this module
)

_ROWS: str = ".agent-composer-rows"
_STATUS: str = ".agent-composer-status"


async def _register_agent(*, gateway: ChannelGateway, session_id: str) -> ParticipantDAO:
    """Join one agent of the workflow to the queue, as its own process does."""
    return await gateway.register_agent(
        session_id=channel_participant_id_for_session(session_id=session_id), name=f"agent {session_id}"
    )


async def _open_dialog(*, pilot: Pilot[None], app: WorkflowVisualizerApp, session_id: str) -> None:
    """Open one agent's dialog from the list with the keyboard."""
    await _wait_for_sessions(pilot=pilot, app=app, count=2)
    await wait_for_list_focus(pilot=pilot, app=app)
    await pilot.press(*([] if session_id == PARENT_SESSION_ID else ["down"]), "enter")
    await wait_for_dialog(pilot=pilot, app=app, session_id=session_id, transcript=f"Answer of {session_id}")


def _message_box(*, app: WorkflowVisualizerApp) -> Input:
    """Return the open dialog's message box."""
    return app.screen.query_one("#agent-composer-input", Input)


async def _type_message(*, pilot: Pilot[None], app: WorkflowVisualizerApp, text: str) -> None:
    """Move from the transcript to the message box and type; nothing is sent yet."""
    await pilot.press("tab")
    assert app.focused is _message_box(app=app)
    await pilot.press(*("space" if character == " " else character for character in text))
    assert _message_box(app=app).value == text


async def _send_message(*, pilot: Pilot[None], app: WorkflowVisualizerApp, text: str) -> None:
    """Type a message into the dialog's box and press Enter."""
    await _type_message(pilot=pilot, app=app, text=text)
    await pilot.press("enter")


async def _wait_for_box(*, pilot: Pilot[None], app: WorkflowVisualizerApp, selector: str, text: str) -> None:
    """Wait until one part of the message box shows the text on screen."""
    await wait_for_dialog_text(pilot=pilot, app=app, selector=selector, text=text)


async def _wait_for_queue(*, predicate: Callable[[], Awaitable[bool]]) -> None:
    """Wait, with a bound, until the queue file holds what the predicate asks for."""
    async with asyncio.timeout(10):
        while not await predicate():
            await asyncio.sleep(0.02)


async def _only_pending_message(*, gateway: ChannelGateway, agent: ParticipantDAO) -> ChannelMessageDAO:
    """Return the one message that waits for this agent."""
    pending: list[ChannelMessageDAO] = await gateway.list_pending_inbound_messages(recipient_id=agent.id)
    assert len(pending) == 1
    return pending[0]


async def _stored_message(*, gateway: ChannelGateway, message_id: UUID) -> ChannelMessageDAO:
    """Return one message as stored now."""
    stored: Optional[ChannelMessageDAO] = await gateway.find_message(message_id=message_id)
    assert stored is not None
    return stored


async def _stored_participant(*, gateway: ChannelGateway, participant_id: UUID) -> ParticipantDAO:
    """Return one participant as stored now."""
    stored: Optional[ParticipantDAO] = await gateway.find_participant(participant_id=participant_id)
    assert stored is not None
    return stored


async def _reply(
    *, gateway: ChannelGateway, agent: ParticipantDAO, message: ChannelMessageDAO, text: str
) -> ChannelMessageDAO:
    """Answer one message as its agent."""
    return await gateway.send(
        new=NewMessageDAO(
            sender_id=agent.id,
            recipient_id=message.sender_id,
            message_contents=text,
            message_type="reply",
            in_reply_to_id=message.id,
        )
    )


async def _notify(
    *, gateway: ChannelGateway, agent: ParticipantDAO, user_id: UUID, text: str
) -> ChannelMessageDAO:
    """Send one notice from an agent to a user."""
    return await gateway.send(
        new=NewMessageDAO(
            sender_id=agent.id, recipient_id=user_id, message_contents=text, message_type="notice"
        )
    )


# ---------------------------------------------------------------------------
# What happens to a message (A1 to A4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_message_is_queued_accepted_and_answered(
    history_files: WorkflowHistoryFiles, observer: ChannelGateway  # noqa: F811
) -> None:
    """A1: the orchestrator's box shows a message as queued, then accepted, then with its reply."""
    write_two_agents(files=history_files)
    agent: ParticipantDAO = await _register_agent(gateway=observer, session_id=PARENT_SESSION_ID)
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _open_dialog(pilot=pilot, app=app, session_id=PARENT_SESSION_ID)
        await _send_message(pilot=pilot, app=app, text="how far")
        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="… how far")
        message: ChannelMessageDAO = await _only_pending_message(gateway=observer, agent=agent)
        assert (message.message_type, message.message_contents) == ("prompt", "how far")
        assert message.forced_at is None
        user: ParticipantDAO = await _stored_participant(gateway=observer, participant_id=message.sender_id)
        assert user.external_ref == f"visualizer:{PARENT_SESSION_ID}"

        await observer.accept(message_id=message.id)
        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="✓ how far")
        reply: ChannelMessageDAO = await _reply(
            gateway=observer, agent=agent, message=message, text="one part is done"
        )
        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="✓ how far ↩ one part is done")

        async def _is_reply_accepted() -> bool:
            stored: ChannelMessageDAO = await _stored_message(gateway=observer, message_id=reply.id)
            return stored.accepted_at is not None

        await _wait_for_queue(predicate=_is_reply_accepted)


@pytest.mark.asyncio
async def test_message_to_a_sub_agent_is_forced(
    history_files: WorkflowHistoryFiles, observer: ChannelGateway  # noqa: F811
) -> None:
    """A2: plain Enter in a sub-agent's box sends a forced message."""
    write_two_agents(files=history_files)
    agent: ParticipantDAO = await _register_agent(gateway=observer, session_id="child-1")
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _open_dialog(pilot=pilot, app=app, session_id="child-1")
        await _send_message(pilot=pilot, app=app, text="only src")

        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="… (forced) only src")
        message: ChannelMessageDAO = await _only_pending_message(gateway=observer, agent=agent)
        assert message.forced_at is not None


@pytest.mark.asyncio
async def test_cancelled_message_shows_its_reason(
    history_files: WorkflowHistoryFiles, observer: ChannelGateway  # noqa: F811
) -> None:
    """A3: a message the agent never took is shown as cancelled, with the reason the agent closed."""
    write_two_agents(files=history_files)
    agent: ParticipantDAO = await _register_agent(gateway=observer, session_id=PARENT_SESSION_ID)
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _open_dialog(pilot=pilot, app=app, session_id=PARENT_SESSION_ID)
        await _send_message(pilot=pilot, app=app, text="too late")
        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="… too late")
        message: ChannelMessageDAO = await _only_pending_message(gateway=observer, agent=agent)

        await observer.close_agent(session_id=agent.id, reason="aborted")

        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="✗ too late [aborted]")
        stored: ChannelMessageDAO = await _stored_message(gateway=observer, message_id=message.id)
        assert stored.cancelled_at is not None
        assert stored.cancel_reason == "aborted"


@pytest.mark.asyncio
async def test_finished_agent_disables_the_box(
    history_files: WorkflowHistoryFiles, observer: ChannelGateway  # noqa: F811
) -> None:
    """A4: once the agent closed, the box says so, keeps earlier lines and stores nothing more."""
    write_two_agents(files=history_files)
    agent: ParticipantDAO = await _register_agent(gateway=observer, session_id=PARENT_SESSION_ID)
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _open_dialog(pilot=pilot, app=app, session_id=PARENT_SESSION_ID)
        await _send_message(pilot=pilot, app=app, text="first")
        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="… first")
        message: ChannelMessageDAO = await _only_pending_message(gateway=observer, agent=agent)
        await observer.accept(message_id=message.id)
        await pilot.press(*"second")

        await observer.close_agent(session_id=agent.id, reason="completed")
        await pilot.press("enter")

        await _wait_for_box(pilot=pilot, app=app, selector=_STATUS, text=AGENT_FINISHED_NOTICE)
        assert _message_box(app=app).disabled
        await pilot.click("#agent-composer-input")
        await pilot.press("enter")
        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="✓ first")
        sent: list[ChannelMessageDAO] = await observer.list_recent_sent_messages(
            sender_id=message.sender_id, recipient_id=agent.id
        )
        assert [row.id for row in sent] == [message.id]


@pytest.mark.asyncio
async def test_notice_to_the_visualizer_is_shown_literally(
    history_files: WorkflowHistoryFiles, observer: ChannelGateway  # noqa: F811
) -> None:
    """§5.5: a notice for the visualizer's user appears once, with its brackets as text."""
    write_two_agents(files=history_files)
    agent: ParticipantDAO = await _register_agent(gateway=observer, session_id=PARENT_SESSION_ID)
    app: WorkflowVisualizerApp = build_app(files=history_files)

    async with app.run_test(size=DIALOG_SIZE, notifications=True) as pilot:
        await _open_dialog(pilot=pilot, app=app, session_id=PARENT_SESSION_ID)
        await _send_message(pilot=pilot, app=app, text="go")
        await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="… go")
        message: ChannelMessageDAO = await _only_pending_message(gateway=observer, agent=agent)
        await _notify(
            gateway=observer, agent=agent, user_id=message.sender_id, text="part [bold]2[/bold] is done"
        )
        await pump_until(pilot=pilot, predicate=lambda: len(app._notifications) > 0)

        assert [(notice.message, notice.markup) for notice in app._notifications] == [
            ("part [bold]2[/bold] is done", False)
        ]


# ---------------------------------------------------------------------------
# The main app beside it (A5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_operator_is_untouched_by_the_visualizer(
    tmp_path: Path, history_files: WorkflowHistoryFiles, observer: ChannelGateway  # noqa: F811
) -> None:
    """A5: a whole visualizer visit changes nothing of the main app's user, which then works as before."""

    def _build_main_app(*, answer: str, session_id: Optional[str] = None) -> SloTUI:
        """Build the main app for one session on the shared queue file."""
        return SloTUI(
            session=_build_session(
                tmp_path=tmp_path, responses=[AIMessage(content=answer)], session_id=session_id
            ),
            channel_gateway=ChannelGateway(
                repository=ChannelRepository(db_path=queue_path(files=history_files))
            ),
        )

    def _transcript(*, app: SloTUI) -> str:
        """Return the main app's transcript as text."""
        return "\n".join(content for content, _classes in _transcript_lines(app=app))

    write_two_agents(files=history_files)
    agent: ParticipantDAO = await _register_agent(gateway=observer, session_id=PARENT_SESSION_ID)
    first: SloTUI = _build_main_app(answer="unused")
    session_id: str = first._session.session_id
    async with first.run_test() as pilot:
        await pump_until(pilot=pilot, predicate=lambda: first.channel_adapter is not None)
        assert first.channel_adapter is not None
        operator_id: UUID = first.channel_adapter.user_participant.id
    operator: ParticipantDAO = await _stored_participant(gateway=observer, participant_id=operator_id)
    assert operator.external_ref == f"operator:{session_id}"

    visualizer: WorkflowVisualizerApp = build_app(files=history_files)
    async with visualizer.run_test(size=DIALOG_SIZE) as pilot:
        await _open_dialog(pilot=pilot, app=visualizer, session_id=PARENT_SESSION_ID)
        await _send_message(pilot=pilot, app=visualizer, text="hello")
        await _wait_for_box(pilot=pilot, app=visualizer, selector=_ROWS, text="… hello")
        message: ChannelMessageDAO = await _only_pending_message(gateway=observer, agent=agent)

    assert await _stored_participant(gateway=observer, participant_id=operator_id) == operator
    visitor: ParticipantDAO = await _stored_participant(gateway=observer, participant_id=message.sender_id)
    assert (visitor.external_ref, visitor.status) == (f"visualizer:{PARENT_SESSION_ID}", "closed")

    second: SloTUI = _build_main_app(answer="main app answer", session_id=session_id)
    async with second.run_test() as pilot:
        await pump_until(pilot=pilot, predicate=lambda: second.channel_adapter is not None)
        second.query_one(PromptInputComponent).text = "still there"
        await pilot.press("enter")
        await _notify(gateway=observer, agent=agent, user_id=operator_id, text="a notice for the operator")
        await pump_until(
            pilot=pilot,
            predicate=lambda: "a notice for the operator" in _transcript(app=second),
            max_cycles=100,
        )
        assert "a notice for the operator" in _transcript(app=second)

        async def _is_prompt_answered() -> bool:
            conversation: list[ChannelMessageDAO] = await observer.list_conversation_messages(
                agent_session_id=channel_participant_id_for_session(session_id=session_id)
            )
            return "main app answer" in [
                row.message_contents for row in conversation if row.message_type == "reply"
            ]

        await _wait_for_queue(predicate=_is_prompt_answered)


# ---------------------------------------------------------------------------
# A queue that cannot be opened (A6, A7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_viewing_works_without_a_queue(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A6: without a queue the dialog still follows its agent and says why messages cannot be sent."""
    write_two_agents(files=history_files)
    queue_path(files=history_files).parent.write_text("not a directory", encoding="utf-8")
    app: WorkflowVisualizerApp = build_app(files=history_files, follow=True, refresh_seconds=0.05)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _open_dialog(pilot=pilot, app=app, session_id="child-1")
        await _wait_for_box(pilot=pilot, app=app, selector=_STATUS, text=QUEUE_UNAVAILABLE_NOTICE)

        history_files.append_capture(child="child-1", events=_spoken(text="Written meanwhile"))

        await wait_for_dialog(pilot=pilot, app=app, session_id="child-1", transcript="Written meanwhile")
        await _wait_for_box(pilot=pilot, app=app, selector=_STATUS, text=QUEUE_UNAVAILABLE_NOTICE)
        assert app.is_running


@pytest.mark.asyncio
async def test_kept_draft_is_sent_after_recovery(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A7: a draft that could not be sent stays in the box and goes out once the queue works."""
    write_two_agents(files=history_files)
    channels_directory: Path = queue_path(files=history_files).parent
    channels_directory.write_text("not a directory", encoding="utf-8")
    app: WorkflowVisualizerApp = build_app(files=history_files)
    agent_side: ChannelGateway = ChannelGateway(
        repository=ChannelRepository(db_path=queue_path(files=history_files))
    )

    try:
        async with app.run_test(size=DIALOG_SIZE) as pilot:
            await _open_dialog(pilot=pilot, app=app, session_id=PARENT_SESSION_ID)
            await _send_message(pilot=pilot, app=app, text="keep me")
            await _wait_for_box(pilot=pilot, app=app, selector=_STATUS, text=SEND_FAILED_NOTICE)
            assert _message_box(app=app).value == "keep me"

            channels_directory.unlink()
            await agent_side.open()
            agent: ParticipantDAO = await _register_agent(gateway=agent_side, session_id=PARENT_SESSION_ID)
            await pilot.press("enter")

            await _wait_for_box(pilot=pilot, app=app, selector=_ROWS, text="… keep me")
            assert _message_box(app=app).value == ""
            message: ChannelMessageDAO = await _only_pending_message(gateway=agent_side, agent=agent)
            assert message.message_contents == "keep me"
    finally:
        await agent_side.close()


# ---------------------------------------------------------------------------
# One visit after another (A8, A9)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reopening_shows_earlier_messages(
    history_files: WorkflowHistoryFiles, observer: ChannelGateway  # noqa: F811
) -> None:
    """A8: a new visualizer finds the same user, and with it the message and its late reply."""
    write_two_agents(files=history_files)
    agent: ParticipantDAO = await _register_agent(gateway=observer, session_id=PARENT_SESSION_ID)
    first: WorkflowVisualizerApp = build_app(files=history_files)
    async with first.run_test(size=DIALOG_SIZE) as pilot:
        await _open_dialog(pilot=pilot, app=first, session_id=PARENT_SESSION_ID)
        await _send_message(pilot=pilot, app=first, text="any news")
        await _wait_for_box(pilot=pilot, app=first, selector=_ROWS, text="… any news")
        await pilot.press("escape")
        await wait_for_list_focus(pilot=pilot, app=first)
        await pilot.press("q")
        await pump_until(pilot=pilot, predicate=lambda: not first.is_running)
    assert first.return_code == 0
    message: ChannelMessageDAO = await _only_pending_message(gateway=observer, agent=agent)
    user: ParticipantDAO = await _stored_participant(gateway=observer, participant_id=message.sender_id)
    assert user.status == "closed"

    await observer.accept(message_id=message.id)
    await _reply(gateway=observer, agent=agent, message=message, text="a late reply")
    second: WorkflowVisualizerApp = build_app(files=history_files)
    async with second.run_test(size=DIALOG_SIZE) as pilot:
        await _open_dialog(pilot=pilot, app=second, session_id=PARENT_SESSION_ID)
        await _wait_for_box(pilot=pilot, app=second, selector=_ROWS, text="✓ any news ↩ a late reply")
        reopened: ParticipantDAO = await _stored_participant(gateway=observer, participant_id=user.id)
        assert (reopened.external_ref, reopened.status) == (user.external_ref, "open")


@pytest.mark.asyncio
async def test_watching_creates_no_queue(history_files: WorkflowHistoryFiles) -> None:  # noqa: F811
    """A9: a user who only watches leaves no queue file and no user behind."""
    write_two_agents(files=history_files)
    app: WorkflowVisualizerApp = build_app(files=history_files, follow=True, refresh_seconds=0.05)

    async with app.run_test(size=DIALOG_SIZE) as pilot:
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of parent-1")
        await pilot.press("down")
        await _wait_for_pane(pilot=pilot, app=app, text="Answer of child-1")
        await pilot.press("q")
        await pump_until(pilot=pilot, predicate=lambda: not app.is_running)

    assert app.return_code == 0
    assert not queue_path(files=history_files).parent.exists()
