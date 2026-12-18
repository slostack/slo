"""Spec 118.a.3 acceptance: send one approved sidebar answer to the parent.

Journeys drive the real ``SloTUI`` with Pilot, a real SQLite channels database and real
JSONL history under ``tmp_path``; rows are read back through fresh SQLite connections.
Only the model provider is doubled.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Optional
from uuid import UUID

from textual.widgets import Button

from src.agents.slo_agent.channel_delivery.poller import channel_participant_id_for_session
from src.channels.dao import ChannelMessageDAO, NewMessageDAO
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository

from tests.conftest import GatedFauxChatModel
from tests.tui.test_sidebar_discussion import (
    SUBJECT,
    SidebarWorld,
    _open_row,
    answer,
    gated,
    sidebar_world,
    terminal_and_started,
)
from src.tui.workflows.session_progress_screen import SessionProgressScreen


def queue_rows(*, world: SidebarWorld) -> list[tuple[str, str, int]]:
    """Read every prompt row addressed to the parent (id, text, accepted flag) through a fresh SQLite connection."""
    connection: sqlite3.Connection = sqlite3.connect(str(world.history_root.parent / "channels.db"))
    try:
        return [
            (str(row[0]), str(row[1]), int(row[2] is not None))
            for row in connection.execute(
                "SELECT id, message_contents, accepted_at FROM messages"
                " WHERE message_type = 'prompt' AND recipient_id = ? ORDER BY message_index",
                (world.session.session_id,),
            )
        ]
    finally:
        connection.close()


def recipient_ids(*, world: SidebarWorld) -> list[str]:
    """Read the recipient of every prompt row not sent by a sidebar's own operator."""
    connection: sqlite3.Connection = sqlite3.connect(str(world.history_root.parent / "channels.db"))
    try:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT recipient_id FROM messages"
                " WHERE message_type = 'prompt' AND sender_name NOT LIKE 'sidebar %'"
            )
        ]
    finally:
        connection.close()


def button_labels(*, screen: SessionProgressScreen) -> list[str]:
    """Return the painted footer button labels."""
    return [str(button.label) for button in screen.query(Button)]


async def test_private_discussion_end_and_reopen_do_not_send(tmp_path: Path) -> None:
    """Asking 'send this', Escape and reopening history put nothing in the queue or the primary."""
    release: asyncio.Event = asyncio.Event()
    release.set()
    provider: GatedFauxChatModel = gated(content="First.", release=release, contents=["Sent? No."])
    async with sidebar_world(tmp_path=tmp_path, models=[provider]) as world:
        await world.submit(line=f"/sidebar {SUBJECT}")
        await world.wait(description="sidebar modal", predicate=lambda: world.progress_screen() is not None)
        screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
        key = screen.key
        await world.wait(
            description="first answer", predicate=lambda: world.completed_runs(session_id=key.session_id) == 1
        )
        await wait_can_ask(world=world, screen=screen)
        editor = screen.query_one("#sidebar-editor")
        editor.load_text("send this")  # type: ignore[attr-defined]
        editor.focus()
        await world.pilot.press("enter")
        await world.wait(
            description="second answer",
            predicate=lambda: world.completed_runs(session_id=key.session_id) == 2,
        )
        await world.pilot.click("#end-sidebar")
        await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
        await world.wait(
            description="sidebar finalized",
            predicate=lambda: world.sidebar_record(sidebar_id=key.session_id)["sidebar"]["status"] == "completed",  # type: ignore[index]
        )
        _open_row(world=world, key=key)
        await world.wait(description="history opened", predicate=lambda: world.progress_screen() is not None)
        history: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
        assert button_labels(screen=history) == ["Close history"]
        assert queue_rows(world=world) == []
        assert world.completed_runs(session_id=world.session.session_id) == 0
        assert world.draft() == ""


SEND_LABEL: str = "Send to parent"
RETRY_LABEL: str = "Retry send to parent"
UNBOUND_HINT: str = "Send unavailable: no live channel for this session"


def send_button(*, screen: SessionProgressScreen) -> Button:
    """Return the live sidebar's send control."""
    return screen.query_one("#send-to-parent", Button)


async def wait_can_ask(*, world: SidebarWorld, screen: SessionProgressScreen) -> None:
    """Wait until the painted snapshot says the sidebar accepts a question again."""
    await world.wait(
        description="sidebar accepts a question",
        predicate=lambda: screen._snapshot is not None and screen._snapshot.sidebar_phase == "ready",
    )


async def start_answered_sidebar(*, world: SidebarWorld) -> SessionProgressScreen:
    """Open a sidebar and wait for its first completed answer."""
    await world.submit(line=f"/sidebar {SUBJECT}")
    await world.wait(description="sidebar modal", predicate=lambda: world.progress_screen() is not None)
    screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
    await world.wait(
        description="sidebar answered",
        predicate=lambda: world.completed_runs(session_id=screen.key.session_id) >= 1,
    )
    return screen


async def test_ineligible_answer_or_binding_cannot_send(tmp_path: Path) -> None:
    """A running turn, a blank answer and an oversized answer leave Send disabled and queue nothing."""
    release: asyncio.Event = asyncio.Event()
    running: GatedFauxChatModel = gated(content="Draft.", release=release, contents=[" \n ", "z" * 66_000])
    async with sidebar_world(tmp_path=tmp_path, models=[running]) as world:
        await world.submit(line=f"/sidebar {SUBJECT}")
        await world.wait(description="modal", predicate=lambda: world.progress_screen() is not None)
        screen: SessionProgressScreen = world.progress_screen()  # type: ignore[assignment]
        await world.wait(description="provider held", predicate=lambda: len(running.provider_calls) == 1)
        assert button_labels(screen=screen) == ["End sidebar", SEND_LABEL]
        assert send_button(screen=screen).disabled
        release.set()
        for text, count in (("blank please", 2), ("oversized please", 3)):
            await world.wait(
                description=f"turn {count - 1} done",
                predicate=lambda: world.completed_runs(session_id=screen.key.session_id) == count - 1,
            )
            await wait_can_ask(world=world, screen=screen)
            editor = screen.query_one("#sidebar-editor")
            editor.load_text(text)  # type: ignore[attr-defined]
            editor.focus()
            await world.pilot.press("enter")
            await world.wait(
                description=f"turn {count} done",
                predicate=lambda: world.completed_runs(session_id=screen.key.session_id) == count,
            )
            await world.pilot.pause()
            assert send_button(screen=screen).disabled
        assert queue_rows(world=world) == []


async def press_send_when_enabled(
    *, world: SidebarWorld, screen: SessionProgressScreen, presses: int = 1
) -> None:
    """Wait for an enabled send control, then press it ``presses`` times before any message is handled."""
    await world.wait(description="send enabled", predicate=lambda: not send_button(screen=screen).disabled)
    for _ in range(presses):
        send_button(screen=screen).press()


def primary_user_events(*, world: SidebarWorld) -> list[dict[str, object]]:
    """Return the primary session's stored ``user_message`` events."""
    return [
        event
        for event in world.sidebar_events(sidebar_id=world.session.session_id)
        if event.get("kind") == "user_message"
    ]


async def test_busy_parent_receives_one_attributed_prompt_per_approval(tmp_path: Path) -> None:
    """Two approvals while the parent is busy: one FIFO row each, exact text, one ``you`` turn each."""
    primary_release: asyncio.Event = asyncio.Event()
    primary = gated(content="p1", release=primary_release, contents=["p2", "p3"])
    sidebar_release: asyncio.Event = asyncio.Event()
    sidebar_release.set()
    sidebar = gated(content="  Go with option 1.\n", release=sidebar_release, contents=["Then option 2."])
    async with sidebar_world(tmp_path=tmp_path, models=[primary, sidebar]) as world:
        try:
            await world.submit(line="primary question")
            await world.wait(
                description="parent busy",
                predicate=lambda: terminal_and_started(world=world, session_id=world.session.session_id)
                == (0, 1),
            )
            screen = await start_answered_sidebar(world=world)
            sid: str = screen.key.session_id
            await press_send_when_enabled(world=world, screen=screen, presses=2)
            await world.wait(description="first row", predicate=lambda: len(queue_rows(world=world)) == 2)
            await world.pilot.pause()
            ((_, first),) = [(row[0], row) for row in queue_rows(world=world)[1:]]
            assert first[1] == f"[From sidebar {sid}, sent on your behalf]\n\n  Go with option 1.\n"
            await wait_can_ask(world=world, screen=screen)
            editor = screen.query_one("#sidebar-editor")
            editor.load_text("and then?")  # type: ignore[attr-defined]
            editor.focus()
            await world.pilot.press("enter")
            await world.wait(
                description="second answer", predicate=lambda: world.completed_runs(session_id=sid) == 2
            )
            await press_send_when_enabled(world=world, screen=screen)
            await world.wait(description="second row", predicate=lambda: len(queue_rows(world=world)) == 3)
            rows = queue_rows(world=world)[1:]
            assert rows[1][1] == f"[From sidebar {sid}, sent on your behalf]\n\nThen option 2."
            assert len({row[0] for row in rows}) == 2 and all(row[2] == 0 for row in rows)
            primary_release.set()
            await world.wait(
                description="primary drained", predicate=lambda: len(primary_user_events(world=world)) == 3
            )
            events = primary_user_events(world=world)
            assert [e["payload"]["metadata"].get("channel_message_id") for e in events[1:]] == [r[0] for r in rows]  # type: ignore[index]
            crossing = " ".join(str(e["payload"].get("content")) for e in events)  # type: ignore[union-attr, attr-defined]
            assert SUBJECT not in crossing and "and then?" not in crossing
        finally:
            primary_release.set()


class FailOnceGateway(ChannelGateway):
    """Real gateway whose next ``send`` fails the way a locked SQLite database does."""

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Wrap a real repository and record every envelope offered to ``send``."""
        super().__init__(repository=repository)
        self.fail_next: bool = False
        self.attempts: list[NewMessageDAO] = []

    async def send(self, *, new: NewMessageDAO) -> ChannelMessageDAO:
        """Fail once when armed, otherwise insert for real."""
        self.attempts.append(new)
        if self.fail_next:
            self.fail_next = False
            raise sqlite3.OperationalError("database is locked")
        return await super().send(new=new)


async def test_retry_after_real_enqueue_failure_sends_only_the_approved_answer(tmp_path: Path) -> None:
    """A failed admission stores nothing; Retry stores one row with the original id, time and text."""
    gateway: FailOnceGateway = FailOnceGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    sidebar = answer(content="Approved text.")
    async with sidebar_world(
        tmp_path=tmp_path, models=[sidebar, answer(content="parent ran")], channel_gateway=gateway
    ) as world:
        screen = await start_answered_sidebar(world=world)
        await wait_can_ask(world=world, screen=screen)
        gateway.fail_next = True
        await press_send_when_enabled(world=world, screen=screen)
        await world.wait(
            description="unconfirmed notice", predicate=lambda: "Send not confirmed" in world.notices()
        )
        await world.wait(
            description="retry offered", predicate=lambda: button_labels(screen=screen)[-1] == RETRY_LABEL
        )
        assert queue_rows(world=world) == []
        await press_send_when_enabled(world=world, screen=screen)
        await world.wait(description="row stored", predicate=lambda: len(queue_rows(world=world)) == 1)
        first, second = gateway.attempts[-2:]
        assert first == second
        stored = await gateway.find_message(message_id=first.id)
        assert stored is not None and stored.sent_at == first.sent_at
        assert stored.message_contents.endswith("\n\nApproved text.")


def cancelled_flags(*, world: SidebarWorld) -> list[bool]:
    """Read ``cancelled_at is not null`` of every prompt row through a fresh SQLite connection."""
    connection: sqlite3.Connection = sqlite3.connect(str(world.history_root.parent / "channels.db"))
    try:
        rows = connection.execute(
            "SELECT cancelled_at IS NOT NULL FROM messages"
            " WHERE message_type = 'prompt' AND recipient_id = ? ORDER BY message_index",
            (world.session.session_id,),
        ).fetchall()
        return [bool(row[0]) for row in rows]
    finally:
        connection.close()


async def test_cancel_unclaimed_approval_leaves_parent_unchanged(tmp_path: Path) -> None:
    """Cancelling the queued approval before the parent is idle: no model input, no re-send."""
    primary_release: asyncio.Event = asyncio.Event()
    primary = gated(content="p1", release=primary_release, contents=["never"])
    sidebar = answer(content="Hold that thought.")
    async with sidebar_world(tmp_path=tmp_path, models=[primary, sidebar]) as world:
        try:
            await world.submit(line="primary question")
            await world.wait(
                description="parent busy",
                predicate=lambda: terminal_and_started(world=world, session_id=world.session.session_id)
                == (0, 1),
            )
            screen = await start_answered_sidebar(world=world)
            await press_send_when_enabled(world=world, screen=screen)
            await world.wait(description="row queued", predicate=lambda: len(queue_rows(world=world)) == 2)
            adapter = world.app.channel_adapter
            assert adapter is not None
            assert await adapter.cancel(message_id=UUID(queue_rows(world=world)[1][0]))
        finally:
            primary_release.set()
        await world.wait(
            description="primary done",
            predicate=lambda: terminal_and_started(world=world, session_id=world.session.session_id)
            == (1, 1),
        )
        await world.pilot.pause()
        assert cancelled_flags(world=world) == [False, True]
        assert len(primary_user_events(world=world)) == 1 and len(primary.provider_calls) <= 1
        assert send_button(screen=screen).disabled


class HoldingGateway(ChannelGateway):
    """Real gateway whose ``send`` waits for the test before it commits."""

    def __init__(self, *, repository: ChannelRepository) -> None:
        """Wrap a real repository; sends pass straight through until ``hold`` is set."""
        super().__init__(repository=repository)
        self.hold: Optional[asyncio.Event] = None
        self.entered: asyncio.Event = asyncio.Event()

    async def send(self, *, new: NewMessageDAO) -> ChannelMessageDAO:
        """Wait on ``hold`` when armed, then insert for real."""
        if self.hold is not None:
            self.entered.set()
            await self.hold.wait()
        return await super().send(new=new)


async def test_new_binding_and_history_do_not_retarget_an_approval(tmp_path: Path) -> None:
    """``/new`` waits for an admitted send; the row stays with the old parent and the new one gets nothing."""
    gateway: HoldingGateway = HoldingGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    async with sidebar_world(
        tmp_path=tmp_path,
        models=[answer(content="Old parent only."), answer(content="unused")],
        channel_gateway=gateway,
    ) as world:
        old_parent: str = world.session.session_id
        await world.wait(description="poller", predicate=lambda: world.session.channel_poller is not None)
        world.session.channel_poller.pause(reason="test")  # type: ignore[union-attr]
        screen = await start_answered_sidebar(world=world)
        await wait_can_ask(world=world, screen=screen)
        gateway.hold = asyncio.Event()
        try:
            await press_send_when_enabled(world=world, screen=screen)
            await world.wait(description="send in flight", predicate=gateway.entered.is_set)
            await world.pilot.press("escape")
            await world.wait(description="modal dismissed", predicate=lambda: world.progress_screen() is None)
            new_session = asyncio.create_task(world.app._dispatch_slash_command(line="/new"))
            await asyncio.sleep(0.5)
            assert world.app._session.session_id == old_parent, "rebinding waits for the admitted send"
        finally:
            gateway.hold.set()
        await world.wait(
            description="new session adopted", predicate=lambda: world.app._session.session_id != old_parent
        )
        await new_session
        (row,) = queue_rows(world=world)
        assert row[1].endswith("\n\nOld parent only.")
        assert recipient_ids(world=world) == [str(channel_participant_id_for_session(session_id=old_parent))]
