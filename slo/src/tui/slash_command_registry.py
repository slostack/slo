"""Canonical slash-command metadata for the Slo TUI."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from src.tui.tree_export_format import TreeExportFormat

__all__ = [
    "SlashArgumentMode",
    "SlashCommandRegistry",
    "SlashCommandSpecDAO",
    "WORKFLOWS_USAGE",
    "build_default_registry",
]


SlashArgumentMode = Literal["none", "free_text", "enumerated"]
"""Argument-behavior vocabulary for one slash command."""

WORKFLOWS_USAGE: str = (
    "/workflows [abort <workflow-id> | dismiss <workflow-id> | resume <workflow-id>"
    " | tui dismiss [<workflow-id>] | tui show]"
)
"""``/workflows`` usage shared by the registry, ``/help`` and the router's usage line."""


class SlashCommandSpecDAO(BaseModel):
    """Presentation metadata for one slash command.

    Attributes:
        name (str): Canonical slash token without the leading slash.
        description (str): Human-readable one-line description.
        aliases (list[str]): Alternate tokens routed to ``name``.
        argument_mode (SlashArgumentMode): Whether the command accepts
            no args, free text, or enumerated suggestions.
        usage (Optional[str]): Explicit usage string when the command
            accepts arguments.
        argument_hint (Optional[str]): Short hint shown by the future
            suggestion engine before arguments are chosen.
        display_order (int): Stable ordering for ``/help`` and menus.
        shows_activity (bool): Whether the TUI shows a live activity indicator
            while the command runs. Only long-running commands set this.
        argument_choices (list[str]): Whole argument strings the command
            accepts, in menu order (114.b.P). The desktop offers them as a
            picker. Empty when the arguments are free text or depend on the
            session (``/reasoning`` levels depend on the model).
        tui_only (bool): Whether only the terminal UI may run the command (118.a.2).
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    aliases: list[str] = Field(default_factory=list)
    argument_mode: SlashArgumentMode = "none"
    usage: Optional[str] = None
    argument_hint: Optional[str] = None
    display_order: int = 0
    shows_activity: bool = False
    argument_choices: list[str] = Field(default_factory=list)
    tui_only: bool = Field(
        default=False,
        description="True when only the terminal UI may run the command; channels and the desktop refuse or omit it.",
    )
    """True when only the terminal UI may run the command; channels and the desktop refuse or omit it."""


class SlashCommandRegistry:
    """Indexed registry of slash-command metadata.

    The registry owns canonical naming, alias resolution, and ordered
    iteration. It deliberately does not own side-effect handlers.
    """

    def __init__(self, *, commands: list[SlashCommandSpecDAO]) -> None:
        """Index the provided command specs.

        Args:
            commands (list[SlashCommandSpecDAO]): Canonical command specs.

        Raises:
            ValueError: When canonical names or aliases collide.
        """
        self._commands_by_name: dict[str, SlashCommandSpecDAO] = {}
        self._canonical_by_token: dict[str, str] = {}
        for command in commands:
            self._register(command=command)

    def register(self, *, command: SlashCommandSpecDAO) -> None:
        """Register one extension command through the canonical collision owner.

        Args:
            command (SlashCommandSpecDAO): Built-in or plugin command metadata.

        Raises:
            ValueError: When a built-in, plugin, or alias token is already bound.
        """
        self._register(command=command)

    def _register(self, *, command: SlashCommandSpecDAO) -> None:
        """Add one command and its aliases to the registry.

        Args:
            command (SlashCommandSpecDAO): Command to register.

        Raises:
            ValueError: When the command name or any alias is duplicated.
        """
        self._ensure_command_name_is_unique(command=command)
        self._commands_by_name[command.name] = command
        self._bind_command_tokens(command=command)

    def _ensure_command_name_is_unique(self, *, command: SlashCommandSpecDAO) -> None:
        """Reject duplicate canonical command names.

        Args:
            command (SlashCommandSpecDAO): Command being added.

        Raises:
            ValueError: When the canonical command name is already present.
        """
        if command.name in self._commands_by_name:
            raise ValueError(f"Duplicate slash command: {command.name}")

    def _bind_command_tokens(self, *, command: SlashCommandSpecDAO) -> None:
        """Bind the command name and aliases to the canonical name.

        Args:
            command (SlashCommandSpecDAO): Command whose tokens are bound.
        """
        self._bind_token(token=command.name, canonical_name=command.name)
        for alias in command.aliases:
            self._bind_token(token=alias, canonical_name=command.name)

    def _bind_token(self, *, token: str, canonical_name: str) -> None:
        """Bind one raw token to its canonical command name.

        Args:
            token (str): Raw token typed by the user.
            canonical_name (str): Canonical command name.

        Raises:
            ValueError: When the token is already bound.
        """
        if token in self._canonical_by_token:
            raise ValueError(f"Duplicate slash token: {token}")
        self._canonical_by_token[token] = canonical_name

    def split_command_token(self, *, line: str) -> tuple[str, str]:
        """Split a slash line into its command token and the text after one separator.

        The token ends at the first whitespace character. Only an ASCII space or one line break
        (a CRLF pair counts as one) is consumed as the separator; any other whitespace, such as a
        tab or a no-break space, stays at the start of ``rest`` so ``/sidebar`` can refuse it.
        Nothing else is trimmed. This is the only place a slash token is split.

        Args:
            line (str): A line that normally starts with ``/``.

        Returns:
            tuple[str, str]: ``(token, rest)``; ``rest`` is empty when no separator follows.
        """
        body: str = line.removeprefix("/")
        token_length: int = next((index for index, char in enumerate(body) if char.isspace()), len(body))
        separator: str = body[token_length : token_length + 2]
        separator_length: int = 2 if separator == "\r\n" else 1 if separator[:1] in (" ", "\r", "\n") else 0
        return body[:token_length], body[token_length + separator_length :]

    def resolve(self, *, token: str) -> Optional[SlashCommandSpecDAO]:
        """Resolve one raw token to a command spec.

        Args:
            token (str): Raw token without the leading slash.

        Returns:
            Optional[SlashCommandSpecDAO]: Matching command, or ``None``.
        """
        canonical_name: Optional[str] = self._canonical_by_token.get(token)
        if canonical_name is None:
            return None
        return self._commands_by_name[canonical_name]

    def ordered_commands(self) -> list[SlashCommandSpecDAO]:
        """Return commands in stable display order.

        Returns:
            list[SlashCommandSpecDAO]: Ordered canonical commands.
        """
        return sorted(
            self._commands_by_name.values(),
            key=lambda command: (command.display_order, command.name),
        )


_DEFAULT_COMMANDS: list[SlashCommandSpecDAO] = [
    SlashCommandSpecDAO(
        name="help",
        description="this message",
        aliases=["h", "?"],
        display_order=10,
    ),
    SlashCommandSpecDAO(
        name="clear",
        description="clear the transcript",
        display_order=20,
    ),
    SlashCommandSpecDAO(
        name="exit",
        description="quit the TUI",
        aliases=["quit", "q"],
        display_order=30,
    ),
    SlashCommandSpecDAO(
        name="code",
        description="open an existing file or directory in a separate editor pane",
        argument_mode="free_text",
        usage="/code <path>",
        argument_hint="path",
        display_order=39,
    ),
    SlashCommandSpecDAO(
        name="cwd",
        description="show the workdir",
        display_order=40,
    ),
    SlashCommandSpecDAO(
        name="abort",
        description="abort the in-flight prompt",
        display_order=50,
    ),
    SlashCommandSpecDAO(
        name="queue",
        description="list, resume, cancel, edit, or force pending prompts",
        argument_mode="free_text",
        usage="/queue [resume | cancel <n|all> | edit <n> | force <n>] (bare: list)",
        argument_hint="resume | cancel <n|all> | edit <n> | force <n>",
        argument_choices=["resume", "cancel all"],
        display_order=55,
    ),
    SlashCommandSpecDAO(
        name="steer",
        description="send a forced message (joins the current run at the next boundary)",
        aliases=["force"],
        argument_mode="free_text",
        usage="/steer <message>",
        argument_hint="message",
        display_order=60,
    ),
    SlashCommandSpecDAO(
        name="auth",
        description="sign in / change provider",
        display_order=70,
    ),
    SlashCommandSpecDAO(
        name="connect",
        description="connect, inspect, refresh, disconnect or revoke an external account",
        argument_mode="free_text",
        usage="/connect [connector_id]",
        argument_hint="connector_id",
        display_order=72,
    ),
    SlashCommandSpecDAO(
        name="workflows",
        description=(
            "list detached workflows; abort <id>; dismiss <id>; resume <id>; "
            "tui dismiss [<id>] hides displayed groups; tui show restores them"
        ),
        aliases=["wf"],
        argument_mode="enumerated",
        usage=WORKFLOWS_USAGE,
        argument_hint="abort <id> | dismiss <id> | resume <id> | tui dismiss [<id>]",
        argument_choices=["tui show", "tui dismiss"],
        display_order=75,
    ),
    SlashCommandSpecDAO(
        name="sidebar",
        description="discuss a point privately in a sidebar; nothing returns to this session unless you send it",
        argument_mode="free_text",
        usage="/sidebar <subject> (optional Markdown quote or code block)",
        argument_hint="subject",
        display_order=76,
        tui_only=True,
    ),
    SlashCommandSpecDAO(
        name="schedules",
        description="list saved schedules; add 'disabled' for stopped ones",
        argument_mode="enumerated",
        usage="/schedules [disabled]",
        argument_hint="disabled",
        argument_choices=["disabled"],
        display_order=78,
    ),
    SlashCommandSpecDAO(
        name="model",
        description="list, refresh, or switch supported models",
        argument_mode="enumerated",
        usage="/model [refresh|name]",
        argument_hint="model name",
        argument_choices=["refresh"],
        display_order=80,
    ),
    SlashCommandSpecDAO(
        name="reasoning",
        description="list or switch reasoning level",
        argument_mode="enumerated",
        usage="/reasoning [level]",
        argument_hint="off|minimal|low|medium|high|xhigh|max",
        display_order=90,
    ),
    SlashCommandSpecDAO(
        name="theme",
        description="toggle between slo-dark and slo-default themes",
        display_order=92,
    ),
    SlashCommandSpecDAO(
        name="tree",
        description="show session history as a tree",
        argument_mode="enumerated",
        usage="/tree [textual|markdown|html]",
        argument_hint="format",
        argument_choices=[tree_format.value for tree_format in TreeExportFormat],
        display_order=93,
    ),
    SlashCommandSpecDAO(
        name="context-window",
        description="show context-window capacity and usage",
        argument_mode="none",
        display_order=94,
    ),
    SlashCommandSpecDAO(
        name="new",
        description="start a brand-new session",
        argument_mode="free_text",
        usage="/new [session name]",
        argument_hint="optional session name",
        display_order=95,
    ),
    SlashCommandSpecDAO(
        name="compact",
        description="compact session history now",
        argument_mode="none",
        display_order=96,
        shows_activity=True,
    ),
    SlashCommandSpecDAO(
        name="diff",
        description="show git diff for a file",
        argument_mode="free_text",
        usage="/diff <repository-relative-path>",
        argument_hint="repository-relative path",
        display_order=97,
    ),
    SlashCommandSpecDAO(
        name="rename",
        description="rename the current session",
        argument_mode="free_text",
        usage="/rename <session name>",
        argument_hint="session name",
        display_order=100,
    ),
    SlashCommandSpecDAO(
        name="plugins",
        description="list plugins; trust or reload plugin registrations",
        argument_mode="enumerated",
        argument_choices=["trust", "reload"],
        display_order=98,
    ),
    SlashCommandSpecDAO(
        name="preferences",
        description="show or clear saved model/reasoning preferences",
        argument_mode="enumerated",
        usage="/preferences  |  /preferences clear",
        argument_hint="clear",
        argument_choices=["clear"],
        display_order=105,
    ),
]


def build_default_registry() -> SlashCommandRegistry:
    """Build Slo's default slash-command registry.

    Returns:
        SlashCommandRegistry: Canonical registry for the shipped command set.
    """
    return SlashCommandRegistry(commands=list(_DEFAULT_COMMANDS))
