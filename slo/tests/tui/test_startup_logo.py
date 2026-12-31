"""The startup logo shows in an empty conversation and leaves with the first message."""

from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.tui.app import SloTUI
from src.tui.widgets.startup_logo import StartupLogo


def _app(*, root: Path) -> SloTUI:
    """Build the real app around a scripted model."""
    agent = SloAgent(llm=FauxChatModel(responses=[AIMessage(content="hi")]), cwd=str(root), tools=[])
    return SloTUI(session=SloAgentSession(agent=agent, workdir=root, session_id=str(uuid4())))


@pytest.mark.parametrize("size", [(120, 40), (80, 24), (60, 24)])
async def test_logo_and_caption_are_centred_until_the_first_message(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    """The art stands above its caption in the middle of the pane, then the conversation takes over."""
    app = _app(root=tmp_path)
    async with app.run_test(size=size) as pilot:
        await pilot.pause(0.3)
        logo = app.query_one(StartupLogo)
        rows = [strip.text for strip in app.screen._compositor.render_strips()]
        art = next(index for index, row in enumerate(rows) if "█████" in row)
        assert art < next(index for index, row in enumerate(rows) if "/help" in row)
        area = app._chat_transcript.region
        assert abs(logo.region.center[1] - area.center[1]) <= 1
        await app._chat_transcript.mount_user_message_block(text="hello")
        await pilot.pause()
        assert not logo.display
        assert app._chat_transcript._transcript_scroll.region.height == area.height


async def test_new_session_shows_the_logo_again(tmp_path: Path) -> None:
    """The replacement session starts empty, so its logo is visible."""
    app = _app(root=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._chat_transcript.hide_startup_logo()
        assert not app.query_one(StartupLogo).display
        await app._refresh_replacement_ui()
        assert app.query_one(StartupLogo).display


async def test_notices_stay_below_the_logo_after_a_resize(tmp_path: Path) -> None:
    """Too many notices scroll below the logo; a tiny pane shows only the notices."""
    app = _app(root=tmp_path)
    async with app.run_test(size=(80, 24)) as pilot:
        for index in range(6):
            await app._write_lifecycle_notice(content=f"warning {index}", classes="tool-result")
        await pilot.resize_terminal(40, 12)
        await pilot.pause(0.3)
        logo = app.query_one(StartupLogo)
        assert not logo.display
        await pilot.resize_terminal(80, 24)
        await pilot.pause(0.3)
        assert logo.display
        assert logo.region.bottom <= app._chat_transcript._transcript_scroll.region.y
        assert any("warning 5" in strip.text for strip in app.screen._compositor.render_strips())


async def test_catalog_progress_is_replaced_by_its_result(tmp_path: Path) -> None:
    """The finished step leaves one line, not a trail."""
    app = _app(root=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._prepare_mounted_session(session=app._session)
        assert app._chat_transcript._adapter.lines == [("Model catalog ready.", "tool-result")]
