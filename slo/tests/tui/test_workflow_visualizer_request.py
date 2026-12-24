"""An operator's summary-line request opens the visualizer even with auto-visualize off (B7)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from textual.widgets import Static

from config import cfg as cfg_module
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.tui.app import SloTUI
from src.tui.widgets.sub_agent_fleet_panel import SubAgentFleetPanel
from tests.tui.test_chat_transcript_app_integration import ObservedSession, RecordingLauncher, session_config


def sub_agent_notices(*, app: SloTUI) -> list[str]:
    """Return the one-line sub-agent notices the app has written.

    Args:
        app (SloTUI): Running app under test.

    Returns:
        list[str]: Notice texts in mount order.
    """
    return [str(widget.content) for widget in app.query(Static) if widget.has_class("sub-agent-notice")]


async def test_operator_request_launches_only_the_requested_parent_when_auto_visualize_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The automatic launch stays skipped; the explicit request opens exactly its parent."""
    monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="0")
    session: ObservedSession = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    launcher: RecordingLauncher = RecordingLauncher(launched=True)
    app: SloTUI = SloTUI(session=session, visualizer_launcher=launcher)
    async with app.run_test() as pilot:
        await session.event_relay(
            AgentStreamEventDAO(kind="sub_agent_spawned", sub_agent_id="c", task_id="t")
        )
        await pilot.pause()
        assert app._visualizer_launch_tasks == {}
        app.post_message(SubAgentFleetPanel.VisualizerRequested(parent_session_id="summary-parent"))
        await pilot.pause()
        await asyncio.gather(*tuple(app._visualizer_launch_tasks.values()))
        await pilot.pause()
        assert launcher.calls == ["summary-parent"]
        assert "⊇ Opened workflow visualizer in a new window." in sub_agent_notices(app=app)


def terminal_app_stub(*, tmp_path: Path) -> Path:
    """Create a new regular executable to name as the configured terminal app.

    The suite-wide spawn guard in ``tests/conftest.py`` stops before any process
    starts, so the stub is resolved as the terminal but never executed.

    Args:
        tmp_path (Path): The test's temporary directory; the stub is written only there.

    Returns:
        Path: Absolute path of the executable stub.
    """
    stub: Path = tmp_path / "terminal-app-stub"
    stub.write_text(data="#!/bin/sh\nexit 0\n")
    stub.chmod(mode=0o755)
    return stub


async def test_operator_request_reaches_the_production_launcher_when_auto_visualize_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an injected launcher, the request passes every setting check and opens a window."""
    monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="0")
    monkeypatch.setattr(
        target=cfg_module,
        name="VISUALIZER_TERMINAL_APP",
        value=str(terminal_app_stub(tmp_path=tmp_path)),
    )
    session: ObservedSession = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    app: SloTUI = SloTUI(session=session)
    async with app.run_test() as pilot:
        app.post_message(SubAgentFleetPanel.VisualizerRequested(parent_session_id="summary-parent"))
        await pilot.pause()
        await asyncio.gather(*tuple(app._visualizer_launch_tasks.values()))
        await pilot.pause()
        notices: list[str] = sub_agent_notices(app=app)
        assert "⊇ Opened workflow visualizer in a new window." in notices
        assert not any("slo visualize --session summary-parent" in notice for notice in notices)


async def test_failed_operator_request_writes_the_manual_command_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed launch reuses the existing notice naming the manual command."""
    monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="0")
    session: ObservedSession = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    launcher: RecordingLauncher = RecordingLauncher(launched=False)
    app: SloTUI = SloTUI(session=session, visualizer_launcher=launcher)
    async with app.run_test() as pilot:
        app.post_message(SubAgentFleetPanel.VisualizerRequested(parent_session_id="summary-parent"))
        await pilot.pause()
        await asyncio.gather(*tuple(app._visualizer_launch_tasks.values()))
        await pilot.pause()
        assert launcher.calls == ["summary-parent"]
        assert any(
            "slo visualize --session summary-parent --follow" in notice
            for notice in sub_agent_notices(app=app)
        )


async def test_repeated_operator_request_while_pending_launches_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second request for the same parent joins the pending launch."""
    monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="0")
    session: ObservedSession = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    launcher: RecordingLauncher = RecordingLauncher(launched=True)
    app: SloTUI = SloTUI(session=session, visualizer_launcher=launcher)
    async with app.run_test() as pilot:
        request: SubAgentFleetPanel.VisualizerRequested = SubAgentFleetPanel.VisualizerRequested(
            parent_session_id="summary-parent"
        )
        app.on_sub_agent_fleet_panel_visualizer_requested(message=request)
        app.on_sub_agent_fleet_panel_visualizer_requested(message=request)
        assert tuple(app._visualizer_launch_tasks) == ("summary-parent",)
        await asyncio.gather(*tuple(app._visualizer_launch_tasks.values()))
        await pilot.pause()
        assert launcher.calls == ["summary-parent"]
