"""An operator's summary-line request opens the visualizer even with auto-visualize off (B7)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from textual.widgets import Static

from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.tui.app import SloTUI
from src.tui.visualizer_launcher import VisualizerLauncher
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
    monkeypatch.setenv("SLO_AUTO_VISUALIZE", "0")
    session = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    launcher = RecordingLauncher(launched=True)
    app = SloTUI(session=session, visualizer_launcher=launcher)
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


async def test_operator_request_reaches_the_production_launcher_when_auto_visualize_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an injected launcher, the request passes every setting check down to the OS spawn."""
    monkeypatch.setenv("SLO_AUTO_VISUALIZE", "0")
    spawned: list[list[str]] = []
    monkeypatch.setattr(VisualizerLauncher, "_default_spawn", staticmethod(spawned.append))
    monkeypatch.setattr(
        VisualizerLauncher, "_resolve_linux_terminal", classmethod(lambda cls: "fake-terminal")
    )
    session = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    app = SloTUI(session=session)
    async with app.run_test() as pilot:
        app.post_message(SubAgentFleetPanel.VisualizerRequested(parent_session_id="summary-parent"))
        await pilot.pause()
        await asyncio.gather(*tuple(app._visualizer_launch_tasks.values()))
        await pilot.pause()
    [argv] = spawned
    assert "summary-parent" in " ".join(argv)


async def test_failed_operator_request_writes_the_manual_command_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed launch reuses the existing notice naming the manual command."""
    monkeypatch.setenv("SLO_AUTO_VISUALIZE", "0")
    session = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    launcher = RecordingLauncher(launched=False)
    app = SloTUI(session=session, visualizer_launcher=launcher)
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
    monkeypatch.setenv("SLO_AUTO_VISUALIZE", "0")
    session = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    launcher = RecordingLauncher(launched=True)
    app = SloTUI(session=session, visualizer_launcher=launcher)
    async with app.run_test() as pilot:
        request = SubAgentFleetPanel.VisualizerRequested(parent_session_id="summary-parent")
        app.on_sub_agent_fleet_panel_visualizer_requested(request)
        app.on_sub_agent_fleet_panel_visualizer_requested(request)
        assert tuple(app._visualizer_launch_tasks) == ("summary-parent",)
        await asyncio.gather(*tuple(app._visualizer_launch_tasks.values()))
        await pilot.pause()
        assert launcher.calls == ["summary-parent"]
