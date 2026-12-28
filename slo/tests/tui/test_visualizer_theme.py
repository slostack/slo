"""The visualizer window opens in the theme chosen in the main app (spec 124.a.5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from config import cfg as cfg_module
from src.agents.slo_agent.herdr.dao import VisualizerLaunchOutcomeDAO
from src.tui.visualizer_launcher import VisualizerLauncher
from tests.tui.test_chat_transcript_app_integration import ObservedSession, session_config
from tests.tui.test_workflow_visualizer_request import terminal_app_stub


async def test_terminal_route_names_the_theme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A4: outside Herdr, the async route starts a terminal command that names the theme."""
    started: list[list[str]] = []

    class RecordingVisualizerLauncher(VisualizerLauncher):
        """Run the real launcher, but record the process start."""

        @staticmethod
        def _default_spawn(argv: list[str]) -> object:
            """Record the terminal argv instead of starting it.

            Args:
                argv (list[str]): Complete terminal command.

            Returns:
                object: Placeholder for the process handle.
            """
            started.append(argv)
            return object()

    monkeypatch.setattr(
        target=cfg_module, name="VISUALIZER_TERMINAL_APP", value=str(terminal_app_stub(tmp_path=tmp_path))
    )
    session: ObservedSession = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    assert session.workflow_visualizer_destination == "platform"

    outcome: VisualizerLaunchOutcomeDAO = await RecordingVisualizerLauncher.launch_async(
        parent_session_id="sess-asked",
        session=session,
        requested_by_operator=True,
        theme_name="slo-default",
    )

    assert outcome.status == "opened"
    [argv] = started
    assert "visualize --session sess-asked --follow --theme slo-default" in argv[-1]
