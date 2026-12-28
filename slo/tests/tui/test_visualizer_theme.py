"""The visualizer window opens in the theme chosen in the main app (spec 124.a.5)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional

import pytest

from config import cfg as cfg_module
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from src.agents.slo_agent.herdr.dao import VisualizerLaunchOutcomeDAO
from src.tui.app import SloTUI
from src.tui.visualizer_launcher import VisualizerLauncher
from tests.tui.test_chat_transcript_app_integration import ObservedSession, session_config
from tests.tui.test_prompt_input_rules import _submit_prompt
from tests.tui.test_workflow_visualizer_request import terminal_app_stub


class RecordingTerminal:
    """Build the real terminal command, but record it instead of opening a window."""

    def __init__(self) -> None:
        """Start with no recorded command."""
        self.commands: list[str] = []

    def __call__(self, *, parent_session_id: str, theme_name: Optional[str]) -> bool:
        """Run the real launcher and record the AppleScript text that holds the command.

        Args:
            parent_session_id (str): Orchestrator whose visualizer was requested.
            theme_name (Optional[str]): Theme to name; None for the default theme.

        Returns:
            bool: The real launcher's result.
        """
        return VisualizerLauncher.launch(
            parent_session_id=parent_session_id,
            theme_name=theme_name,
            platform="darwin",
            requested_by_operator=True,
            spawn=lambda argv: self.commands.append(argv[-1]),
        )


@pytest.mark.parametrize(
    argnames=("theme_switches", "command_end"),
    argvalues=[(0, "--follow"), (1, "--follow --theme slo-default"), (2, "--follow")],
)
async def test_automatic_opening_uses_the_chosen_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, theme_switches: int, command_end: str
) -> None:
    """A1: the first sub-agent opens the visualizer in the theme `/theme` left active."""
    monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="1")
    session: ObservedSession = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
    terminal: RecordingTerminal = RecordingTerminal()
    app: SloTUI = SloTUI(session=session, visualizer_launcher=terminal)
    async with app.run_test() as pilot:
        for _ in range(theme_switches):
            await _submit_prompt(app=app, pilot=pilot, text="/theme")
        await session.event_relay(
            AgentStreamEventDAO(kind="sub_agent_spawned", sub_agent_id="c", task_id="t")
        )
        await pilot.pause()
        await asyncio.gather(*tuple(app._visualizer_launch_tasks.values()))

        # The closing quote ends the command in the AppleScript text: nothing follows it.
        [command] = terminal.commands
        assert f'visualize --session {session.session_id} {command_end}"' in command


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
