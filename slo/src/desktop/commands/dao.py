"""Desktop slash-command DAOs: one command as the desktop offers it, and the list (114.b.P §4.1)."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from src.tui.slash_command_registry import SlashArgumentMode, SlashCommandSpecDAO

__all__ = [
    "SlashCommandListDAO",
    "SlashCommandViewDAO",
]


class SlashCommandViewDAO(BaseModel):
    """One slash command as the desktop's autocomplete and command menu show it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(description="Canonical command name without the leading slash.")
    description: str = Field(description="One-line description, as /help shows it.")
    aliases: list[str] = Field(description="Other names that run the same command.")
    argument_mode: SlashArgumentMode = Field(description="none, free_text or enumerated.")
    usage: Optional[str] = Field(description="Usage line; None when the command takes no argument.")
    argument_hint: Optional[str] = Field(description="Short hint for the argument; None when there is none.")
    argument_choices: list[str] = Field(
        description="Whole argument strings the command accepts, in menu order; empty for free text."
    )

    @classmethod
    def build(cls, *, slash_command_spec: SlashCommandSpecDAO) -> SlashCommandViewDAO:
        """Build the desktop view of one registry command, leaving out TUI-only presentation fields.

        Args:
            slash_command_spec (SlashCommandSpecDAO): The registry's metadata for the command.

        Returns:
            SlashCommandViewDAO: The command as the desktop shows it.
        """
        return cls(
            name=slash_command_spec.name,
            description=slash_command_spec.description,
            aliases=list(slash_command_spec.aliases),
            argument_mode=slash_command_spec.argument_mode,
            usage=slash_command_spec.usage,
            argument_hint=slash_command_spec.argument_hint,
            argument_choices=list(slash_command_spec.argument_choices),
        )


class SlashCommandListDAO(BaseModel):
    """Answer of ``list_slash_commands``: every command in the registry's display order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    commands: list[SlashCommandViewDAO] = Field(description="Commands in display order.")
