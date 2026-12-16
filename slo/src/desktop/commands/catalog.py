"""DesktopSlashCommandCatalog: the slash commands this node's Slo runs, for the desktop (114.b.P §2, §4.1)."""

from __future__ import annotations

from typing import Optional

from src.desktop.commands.dao import SlashCommandListDAO, SlashCommandViewDAO
from src.tui.slash_command_registry import SlashCommandRegistry, build_default_registry

__all__ = ["DesktopSlashCommandCatalog"]


class DesktopSlashCommandCatalog:
    """Answers which slash commands the desktop may offer, straight from the TUI's registry.

    WHAT: Lists the registry's commands in display order as desktop views. The registry stays the
        one source of truth, so a command added to the TUI reaches the desktop unchanged.
    WHO: The desktop helper serves ``list_slash_commands`` with it.
    WHEN: On every request. The shipped registry is static for the helper's life. Plugin commands
        are registered inside a running session, which the helper never runs, so they are not listed.
    """

    def __init__(self, *, registry: Optional[SlashCommandRegistry] = None) -> None:
        """Keep the registry to list.

        Args:
            registry (Optional[SlashCommandRegistry]): Registry to list. Defaults to the shipped one.
        """
        self._registry: SlashCommandRegistry = registry if registry is not None else build_default_registry()

    def list_commands(self) -> SlashCommandListDAO:
        """Return every registry command the desktop may offer, in display order, leaving out TUI-only ones.

        Returns:
            SlashCommandListDAO: The commands as the desktop shows them.
        """
        return SlashCommandListDAO(
            commands=[
                SlashCommandViewDAO.build(slash_command_spec=slash_command_spec)
                for slash_command_spec in self._registry.ordered_commands()
                if not slash_command_spec.tui_only
            ]
        )
