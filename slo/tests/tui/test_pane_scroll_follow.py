"""Tests for orchestrator-pane scroll-follow behavior (28.t.1).

The per-pane ``_PaneHost`` adapter has been removed — the orchestrator
transcript is the only transcript. These tests verify that the existing
scroll-follow policy on the orchestrator pane is intact after the
multi-agent simplification.
"""

from __future__ import annotations

from src.tui.components.chat_transcript.component import ChatTranscriptComponent, TranscriptScrollComponent
from src.tui.components.chat_transcript.commands import TranscriptNoticeDAO
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.providers.faux import FauxChatModel
from src.tui.app import SloTUI
from tests.tui._scroll_settle import pump_until
from tests.tui.authentication._painted_output import wait_for_condition


def _build_session() -> SloAgentSession:
    """Build a minimal faux-backed session.

    Returns:
        SloAgentSession: Session for scroll-follow tests.
    """
    return SloAgentSession(
        agent=SloAgent(
            llm=FauxChatModel(responses=[AIMessage(content="ok")]),
        ),
        workdir=Path(".").resolve(),
        session_id=str(uuid4()),
    )


class TestOrchestratorScrollFollow:
    """Orchestrator-pane scroll-follow behavior is unchanged after the redesign."""

    @pytest.mark.asyncio
    async def test_stream_event_keeps_follow_mode_when_at_bottom(self) -> None:
        """Live events keep the main viewport pinned when already at the bottom."""
        app: SloTUI = SloTUI(session=_build_session())

        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            for idx in range(30):
                await app.query_one(ChatTranscriptComponent).handle(
                    command=TranscriptNoticeDAO(content=f"line {idx}", classes="tool-result")
                )
            await pilot.pause()
            assert app.query_one(ChatTranscriptComponent)._transcript_scroll is not None
            app.query_one(ChatTranscriptComponent)._transcript_scroll.scroll_end(animate=False)
            # Wait for the scroll to actually land before dispatching. _render_event
            # snapshots _transcript_is_at_bottom() at dispatch time; if scroll_end has
            # not settled, the app correctly preserves position and no later pumping
            # can undo that decision. A bare pause() was the flake.
            await pump_until(
                pilot=pilot,
                predicate=lambda: app.query_one(ChatTranscriptComponent)
                ._update_reading_anchor_and_build_follow_snapshot()
                .was_following,
            )
            assert (
                app.query_one(ChatTranscriptComponent)
                ._update_reading_anchor_and_build_follow_snapshot()
                .was_following
            )

            await app._render_event(
                AgentStreamEventDAO(kind="text_delta", delta="new content", iteration=0),
            )
            scroll = app.query_one(ChatTranscriptComponent)._transcript_scroll
            await pump_until(
                pilot=pilot,
                predicate=lambda: (scroll.max_scroll_y - scroll.scroll_y) <= 1.0,
            )

            assert (scroll.max_scroll_y - scroll.scroll_y) <= 1.0

    @pytest.mark.asyncio
    async def test_stream_event_does_not_jump_when_scrolled_up(self) -> None:
        """Live events preserve scroll position when the user is reading history."""
        app: SloTUI = SloTUI(session=_build_session())

        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app._chat_transcript.hide_startup_logo()  # It would resize the pane when the event arrives.
            for idx in range(40):
                await app.query_one(ChatTranscriptComponent).handle(
                    command=TranscriptNoticeDAO(content=f"line {idx}", classes="tool-result")
                )
            assert app.query_one(ChatTranscriptComponent)._transcript_scroll is not None
            transcript: ChatTranscriptComponent = app.query_one(ChatTranscriptComponent)
            scroll: TranscriptScrollComponent = transcript._transcript_scroll
            # Home is refused until the lines are laid out and there is something to scroll.
            await wait_for_condition(
                pilot=pilot,
                predicate=lambda: scroll.max_scroll_y > 0 and transcript._active_pin is None,
                description="transcript laid out and settled at the bottom",
                read_last_value=lambda: (scroll.max_scroll_y, transcript._active_pin),
            )
            # A user scrolls with input actions. scroll_to is not user input: it neither
            # enters reading mode nor cancels a pending move to the bottom.
            scroll.action_scroll_home()
            await wait_for_condition(
                pilot=pilot,
                predicate=lambda: scroll.scroll_y == 0 and transcript._native_navigation is None,
                description="transcript scrolled to the top and navigation settled",
                read_last_value=lambda: (scroll.scroll_y, transcript._native_navigation),
            )
            anchored_y: float = scroll.scroll_y
            max_scroll_before: float = scroll.max_scroll_y

            await app._render_event(
                AgentStreamEventDAO(kind="text_delta", delta="new content", iteration=0),
            )
            # Wait for the new content to be laid out, so a wrongly pulled-down viewport shows.
            await wait_for_condition(
                pilot=pilot,
                predicate=lambda: scroll.max_scroll_y > max_scroll_before,
                description="streamed content laid out below the viewport",
                read_last_value=lambda: (scroll.max_scroll_y, max_scroll_before),
            )

            assert scroll.scroll_y == anchored_y

    @pytest.mark.asyncio
    async def test_flat_line_write_keeps_follow_mode_at_bottom(self) -> None:
        """``_write_adapter_line`` auto-scrolls when viewport was at the bottom."""
        app: SloTUI = SloTUI(session=_build_session())

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for idx in range(40):
                await app.query_one(ChatTranscriptComponent).handle(
                    command=TranscriptNoticeDAO(content=f"line {idx}", classes="tool-result")
                )
            await pilot.pause()
            assert app.query_one(ChatTranscriptComponent)._transcript_scroll is not None
            app.query_one(ChatTranscriptComponent)._transcript_scroll.scroll_end(animate=False)
            await pilot.pause()

            await app.query_one(ChatTranscriptComponent).handle(
                command=TranscriptNoticeDAO(content="tail", classes="tool-result")
            )
            await pilot.pause()

            assert (
                app.query_one(ChatTranscriptComponent)._transcript_scroll.max_scroll_y
                - app.query_one(ChatTranscriptComponent)._transcript_scroll.scroll_y
            ) <= 1.0

    @pytest.mark.asyncio
    async def test_flat_line_write_stays_anchored_when_scrolled_up(self) -> None:
        """``_write_adapter_line`` preserves position when viewport is anchored."""
        app: SloTUI = SloTUI(session=_build_session())

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for idx in range(40):
                await app.query_one(ChatTranscriptComponent).handle(
                    command=TranscriptNoticeDAO(content=f"line {idx}", classes="tool-result")
                )
            assert app.query_one(ChatTranscriptComponent)._transcript_scroll is not None
            transcript: ChatTranscriptComponent = app.query_one(ChatTranscriptComponent)
            scroll: TranscriptScrollComponent = transcript._transcript_scroll
            # Home is refused until the lines are laid out and there is something to scroll.
            await wait_for_condition(
                pilot=pilot,
                predicate=lambda: scroll.max_scroll_y > 0 and transcript._active_pin is None,
                description="transcript laid out and settled at the bottom",
                read_last_value=lambda: (scroll.max_scroll_y, transcript._active_pin),
            )
            # A user scrolls with input actions. scroll_to is not user input: it neither
            # enters reading mode nor cancels a pending move to the bottom.
            scroll.action_scroll_home()
            await wait_for_condition(
                pilot=pilot,
                predicate=lambda: scroll.scroll_y == 0 and transcript._native_navigation is None,
                description="transcript scrolled to the top and navigation settled",
                read_last_value=lambda: (scroll.scroll_y, transcript._native_navigation),
            )
            previous_scroll_y: float = scroll.scroll_y
            max_scroll_before: float = scroll.max_scroll_y

            await transcript.handle(command=TranscriptNoticeDAO(content="tail", classes="tool-result"))
            # Wait for the new line to be laid out, so a wrongly pulled-down viewport shows.
            await wait_for_condition(
                pilot=pilot,
                predicate=lambda: scroll.max_scroll_y > max_scroll_before,
                description="tail line laid out below the viewport",
                read_last_value=lambda: (scroll.max_scroll_y, max_scroll_before),
            )

            assert scroll.scroll_y == previous_scroll_y
            assert scroll.scroll_y < scroll.max_scroll_y
