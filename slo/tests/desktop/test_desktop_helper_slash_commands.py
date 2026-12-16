"""``list_slash_commands`` through the real ``slo desktop-helper`` (114.b.P §4.1).

The desktop's autocomplete and command menu read the TUI's own registry from the node's helper, so a
command added to the TUI shows up in the desktop with no desktop change.
"""

from __future__ import annotations

from pathlib import Path

from src.tui.slash_command_registry import SlashCommandSpecDAO, build_default_registry
from tests.desktop.conftest import HELPER_ARGV, JsonFrame, desktop_helper_process


class TestListSlashCommandsJourney:
    """The helper answers with the registry: order, aliases, argument modes and choices."""

    async def test_helper_lists_the_tui_registry_in_display_order(self, tmp_path: Path) -> None:
        """WHEN the desktop asks for the commands THEN every non-TUI-only registry command comes back in display order."""
        registry_commands: list[SlashCommandSpecDAO] = [
            command for command in build_default_registry().ordered_commands() if not command.tui_only
        ]

        async with desktop_helper_process(argv=HELPER_ARGV, stderr_path=tmp_path / "helper.stderr") as helper:
            response: JsonFrame = await helper.request(operation="list_slash_commands")

        assert response["outcome"] == "ok"
        listed: list[JsonFrame] = response["payload"]["commands"]
        assert [command["name"] for command in listed] == [command.name for command in registry_commands]

    async def test_each_command_carries_its_aliases_mode_and_choices(self, tmp_path: Path) -> None:
        """WHEN commands are listed THEN aliases, argument modes, usage and choices cross the wire as snake_case."""
        async with desktop_helper_process(argv=HELPER_ARGV, stderr_path=tmp_path / "helper.stderr") as helper:
            response: JsonFrame = await helper.request(operation="list_slash_commands")

        commands_by_name: dict[str, JsonFrame] = {
            command["name"]: command for command in response["payload"]["commands"]
        }
        assert commands_by_name["exit"]["aliases"] == ["quit", "q"]
        assert commands_by_name["compact"]["argument_mode"] == "none"
        assert commands_by_name["compact"]["argument_choices"] == []
        assert commands_by_name["tree"] == {
            "name": "tree",
            "description": "show session history as a tree",
            "aliases": [],
            "argument_mode": "enumerated",
            "usage": "/tree [textual|markdown|html]",
            "argument_hint": "format",
            "argument_choices": ["textual", "markdown", "html"],
        }
        assert commands_by_name["model"]["argument_choices"] == ["refresh"]
        assert commands_by_name["reasoning"]["argument_choices"] == []
        assert commands_by_name["rename"]["argument_mode"] == "free_text"
