"""The Slo settings a user may save on a node (114.b.S §4.2).

One owner for which ``SLO_*`` variables are user-facing settings, how each is described, and which
values Slo can read for it. ``config.saved_settings`` loads only these names, and the desktop settings
page shows and validates exactly these. Per-process variables (session, parent, capture and channel ids)
and installer variables are deliberately absent.

Stdlib only, like ``config.cfg``: it is imported before anything else in every Slo process.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Literal, Mapping

__all__ = [
    "SETTING_DEFINITIONS",
    "SETTING_DEFINITIONS_BY_NAME",
    "SETTING_VALUE_MAX_CHARS",
    "SettingDefinition",
    "SettingKind",
]

SettingKind = Literal["path", "text", "secret", "integer", "number", "flag", "choice"]
"""How a value is read: an absolute folder or file, free text, a secret, a whole number, a positive number,
``0``/``1``, or one of a few words."""

SETTING_VALUE_MAX_CHARS: int = 4_096
_CONTROL_CHARACTERS: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f]")
_WHOLE_NUMBER: re.Pattern[str] = re.compile(r"^[0-9]+$")
_FLAG_VALUES: tuple[str, ...] = ("0", "1")


@dataclass(frozen=True)
class SettingDefinition:
    """One user-facing setting: its environment name, how the page shows it, and what values it accepts.

    A frozen dataclass rather than a DAO because this module must stay stdlib-only (see the module note).
    """

    name: str
    label: str
    group: str
    description: str
    kind: SettingKind
    default_hint: str = ""
    """What Slo uses when nothing sets the name, as the user reads it; '' when there is no simple answer."""
    choices: tuple[str, ...] = ()
    """The accepted words of a ``choice`` setting, in display order. Empty for every other kind."""

    @property
    def is_secret(self) -> bool:
        """Whether the value is a credential the page masks and no log may contain.

        Returns:
            bool: True for ``secret`` settings.
        """
        return self.kind == "secret"

    def ensure_valid_value(self, *, value: str) -> None:
        """Raise unless Slo can read ``value`` for this setting.

        The message names the setting's label and never repeats the value, so it is safe to log and to
        show beside a masked secret.

        Args:
            value (str): The value as it would be exported.

        Raises:
            ValueError: The value is empty, too long, holds a control character, or breaks the kind's rule.
        """
        if not value or len(value) > SETTING_VALUE_MAX_CHARS or _CONTROL_CHARACTERS.search(value):
            raise ValueError(f"{self.label} must be one line of at most {SETTING_VALUE_MAX_CHARS} characters.")
        if not _KIND_RULES[self.kind].accepts(value=value, definition=self):
            raise ValueError(f"{self.label} {_KIND_RULES[self.kind].requirement}")


@dataclass(frozen=True)
class _KindRule:
    """What one kind accepts, and how a refusal says so."""

    requirement: str
    check: Callable[[str, SettingDefinition], bool]

    def accepts(self, *, value: str, definition: SettingDefinition) -> bool:
        """Return whether ``value`` passes this kind's check.

        Args:
            value (str): A non-empty one-line value.
            definition (SettingDefinition): The setting, for its choices.

        Returns:
            bool: True when the value passes.
        """
        return self.check(value, definition)


def _is_positive_number(value: str, _definition: SettingDefinition) -> bool:
    """Return whether the value is a finite number above zero (``positive_float_env``'s rule).

    Args:
        value (str): Candidate text.
        _definition (SettingDefinition): Unused; part of the check signature.

    Returns:
        bool: True for a finite number greater than zero.
    """
    try:
        number: float = float(value)
    except ValueError:
        return False
    return math.isfinite(number) and number > 0


_KIND_RULES: Mapping[SettingKind, _KindRule] = MappingProxyType(
    {
        # ``SLO_HOME`` is read without ``~`` expansion, so only an absolute path means the same everywhere.
        "path": _KindRule(requirement="must be an absolute path.", check=lambda value, _: value.startswith("/")),
        "text": _KindRule(requirement="is not valid.", check=lambda _value, _definition: True),
        "secret": _KindRule(requirement="is not valid.", check=lambda _value, _definition: True),
        "integer": _KindRule(requirement="must be a whole number.", check=lambda value, _: bool(_WHOLE_NUMBER.match(value))),
        "number": _KindRule(requirement="must be a number greater than 0.", check=_is_positive_number),
        "flag": _KindRule(requirement="must be 0 (off) or 1 (on).", check=lambda value, _: value in _FLAG_VALUES),
        "choice": _KindRule(
            requirement="must be one of the listed choices.", check=lambda value, definition: value in definition.choices
        ),
    }
)

_FOLDERS: str = "Folders"
_MODELS: str = "Models and providers"
_INTEGRATIONS: str = "Integrations"
_AGENTS: str = "Agents and limits"
_INTERFACE: str = "Interface"
_DIAGNOSTICS: str = "Diagnostics"

SETTING_DEFINITIONS: tuple[SettingDefinition, ...] = (
    # Folders
    SettingDefinition(
        name="SLO_HOME",
        label="Slo home",
        group=_FOLDERS,
        description="Where Slo keeps sessions, channels, credentials and logs. Restart Slo on this node after a change.",
        kind="path",
        default_hint="~/.slo",
    ),
    SettingDefinition(
        name="SLO_KB_DIR",
        label="Knowledge base folder",
        group=_FOLDERS,
        description="The local knowledge base Slo reads and writes.",
        kind="path",
        default_hint="$SLO_HOME/KnowledgeBase/KB",
    ),
    SettingDefinition(
        name="SLO_SKILLS_DIR",
        label="Skills folder",
        group=_FOLDERS,
        description="The vendored skills tree (holds INDEX.md). Leave empty to use the installed package's skills.",
        kind="path",
        default_hint="$SLO_HOME/skills, else the installed package",
    ),
    SettingDefinition(
        name="SLO_USER_SKILLS_DIR",
        label="User skills folder",
        group=_FOLDERS,
        description="Your own skills; they override vendored skills with the same name.",
        kind="path",
        default_hint="$SLO_HOME/user_skills",
    ),
    SettingDefinition(
        name="SLO_USER_WORKFLOWS_DIR",
        label="User workflows folder",
        group=_FOLDERS,
        description="Your own workflows.",
        kind="path",
        default_hint="$SLO_HOME/user_workflows",
    ),
    SettingDefinition(
        name="SLO_SCHEDULES_DIR",
        label="Schedules folder",
        group=_FOLDERS,
        description="Where the scheduler keeps schedules.db.",
        kind="path",
        default_hint="$SLO_HOME/schedules",
    ),
    SettingDefinition(
        name="SLO_CONNECTORS_DIR",
        label="Connectors folder",
        group=_FOLDERS,
        description="Where integration connectors are stored.",
        kind="path",
        default_hint="$SLO_HOME/connectors",
    ),
    SettingDefinition(
        name="SLO_PREFERENCES_FILE",
        label="Preferences file",
        group=_FOLDERS,
        description="The user preferences file.",
        kind="path",
        default_hint="$SLO_HOME/global/preferences.json",
    ),
    SettingDefinition(
        name="SLO_MODEL_CATALOG_OVERRIDES_FILE",
        label="Model catalog overrides file",
        group=_FOLDERS,
        description="A file that adds or changes models in the catalog.",
        kind="path",
    ),
    # Models and providers
    SettingDefinition(
        name="SLO_DEFAULT_MODEL_NAME",
        label="Default model",
        group=_MODELS,
        description="The model a new session starts with.",
        kind="text",
        default_hint="gpt-5.4",
    ),
    SettingDefinition(
        name="SLO_MODEL_POOL",
        label="Model pool",
        group=_MODELS,
        description="Models to rotate between, as Slo's model pool setting reads it.",
        kind="text",
    ),
    SettingDefinition(
        name="SLO_ANTHROPIC_API_KEY",
        label="Anthropic API key",
        group=_MODELS,
        description="Used instead of the saved Anthropic sign-in.",
        kind="secret",
    ),
    SettingDefinition(
        name="SLO_OPENAI_API_KEY",
        label="OpenAI API key",
        group=_MODELS,
        description="Used instead of the saved OpenAI sign-in.",
        kind="secret",
    ),
    SettingDefinition(
        name="SLO_KIMI_FOR_CODING_API_KEY",
        label="Kimi For Coding API key",
        group=_MODELS,
        description="Used instead of the saved Kimi sign-in.",
        kind="secret",
    ),
    SettingDefinition(
        name="SLO_OPENROUTER_API_KEY",
        label="OpenRouter API key",
        group=_MODELS,
        description="Used instead of the saved OpenRouter sign-in.",
        kind="secret",
    ),
    SettingDefinition(
        name="SLO_CLAUDE_BRIDGE_ENABLED",
        label="Claude bridge",
        group=_MODELS,
        description="Run Anthropic models through the Claude CLI when it is installed.",
        kind="flag",
        default_hint="1",
    ),
    SettingDefinition(
        name="SLO_CLAUDE_BRIDGE_EXECUTABLE",
        label="Claude CLI executable",
        group=_MODELS,
        description="The claude executable the bridge starts.",
        kind="path",
        default_hint="claude on PATH",
    ),
    # Integrations
    SettingDefinition(
        name="SLO_GITHUB_TOKEN",
        label="GitHub token",
        group=_INTEGRATIONS,
        description="Used when GITHUB_TOKEN and GH_TOKEN are unset.",
        kind="secret",
    ),
    SettingDefinition(
        name="SLO_GITHUB_API_BASE_URL",
        label="GitHub API URL",
        group=_INTEGRATIONS,
        description="For GitHub Enterprise.",
        kind="text",
        default_hint="https://api.github.com",
    ),
    SettingDefinition(
        name="SLO_GITLAB_TOKEN",
        label="GitLab token",
        group=_INTEGRATIONS,
        description="Used when GITLAB_TOKEN and GLAB_TOKEN are unset.",
        kind="secret",
    ),
    SettingDefinition(
        name="SLO_GITLAB_API_BASE_URL",
        label="GitLab API URL",
        group=_INTEGRATIONS,
        description="For a self-hosted GitLab.",
        kind="text",
        default_hint="https://gitlab.com/api/v4",
    ),
    SettingDefinition(
        name="SLO_ATLASSIAN_SITE_URL",
        label="Atlassian site URL",
        group=_INTEGRATIONS,
        description="Your Jira / Confluence site.",
        kind="text",
    ),
    SettingDefinition(
        name="SLO_ATLASSIAN_EMAIL",
        label="Atlassian email",
        group=_INTEGRATIONS,
        description="The account the Atlassian token belongs to.",
        kind="text",
    ),
    SettingDefinition(
        name="SLO_ATLASSIAN_API_TOKEN",
        label="Atlassian API token",
        group=_INTEGRATIONS,
        description="Token for Jira and Confluence.",
        kind="secret",
    ),
    SettingDefinition(
        name="SLO_TELEGRAM_BOT_TOKEN",
        label="Telegram bot token",
        group=_INTEGRATIONS,
        description="Token of the Telegram connector's bot.",
        kind="secret",
    ),
    SettingDefinition(
        name="SLO_CONNECTOR_PREFER_ENV",
        label="Prefer environment credentials",
        group=_INTEGRATIONS,
        description="Connectors use credentials from the environment before stored ones.",
        kind="flag",
        default_hint="0",
    ),
    # Agents and limits
    SettingDefinition(
        name="SLO_SUBAGENT_MAX_CONCURRENCY",
        label="Sub-agents at once",
        group=_AGENTS,
        description="How many sub-agents may run at the same time.",
        kind="integer",
        default_hint="6",
    ),
    SettingDefinition(
        name="SLO_SUBAGENT_MAX_TASKS",
        label="Sub-agent tasks per request",
        group=_AGENTS,
        description="How many tasks one spawn request may hold.",
        kind="integer",
        default_hint="8",
    ),
    SettingDefinition(
        name="SLO_STREAM_INACTIVITY_TIMEOUT_SECONDS",
        label="Stream inactivity timeout (s)",
        group=_AGENTS,
        description="How long a model stream may stay silent before Slo stops it.",
        kind="number",
        default_hint="10800",
    ),
    SettingDefinition(
        name="SLO_SUBAGENT_INACTIVITY_TIMEOUT_SECONDS",
        label="Sub-agent inactivity timeout (s)",
        group=_AGENTS,
        description="How long a sub-agent may stay silent before Slo stops it.",
        kind="number",
        default_hint="7200",
    ),
    SettingDefinition(
        name="SLO_BASH_DEFAULT_TIMEOUT_SECONDS",
        label="Shell command timeout (s)",
        group=_AGENTS,
        description="Default time limit of the agent's bash tool.",
        kind="number",
    ),
    SettingDefinition(
        name="SLO_MAX_DETACHED_WORKFLOWS",
        label="Detached workflows",
        group=_AGENTS,
        description="How many detached workflows may run at once.",
        kind="integer",
        default_hint="20",
    ),
    SettingDefinition(
        name="SLO_DETACHED_WORKFLOWS",
        label="Detached workflows enabled",
        group=_AGENTS,
        description="Let workflows keep running after the session that started them.",
        kind="flag",
        default_hint="1",
    ),
    SettingDefinition(
        name="SLO_TOPIC_NAMING",
        label="Session topic names",
        group=_AGENTS,
        description="Name sessions from their first completed turn. Set to off to disable.",
        kind="choice",
        choices=("on", "off"),
        default_hint="on",
    ),
    SettingDefinition(
        name="SLO_PLUGINS_DISABLED",
        label="Plugins disabled",
        group=_AGENTS,
        description="Start sessions without plugins.",
        kind="flag",
        default_hint="0",
    ),
    # Interface
    SettingDefinition(
        name="SLO_DEFAULT_THEME",
        label="Terminal theme",
        group=_INTERFACE,
        description="The TUI's theme name.",
        kind="text",
    ),
    SettingDefinition(
        name="SLO_DARK_THEME",
        label="Terminal dark theme",
        group=_INTERFACE,
        description="The TUI's theme name in dark mode.",
        kind="text",
    ),
    SettingDefinition(
        name="SLO_AUTO_VISUALIZE",
        label="Open the workflow visualizer",
        group=_INTERFACE,
        description="Open the visualizer window when the first sub-agent starts.",
        kind="flag",
        default_hint="1",
    ),
    SettingDefinition(
        name="SLO_VISUALIZER_TERMINAL_APP",
        label="Visualizer terminal app",
        group=_INTERFACE,
        description="Terminal or iTerm on macOS; a terminal executable on Linux.",
        kind="text",
    ),
    # Diagnostics
    SettingDefinition(
        name="SLO_LOG_LEVEL",
        label="Log level",
        group=_DIAGNOSTICS,
        description="How much Slo writes to its log.",
        kind="choice",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default_hint="INFO",
    ),
    SettingDefinition(
        name="SLO_LOG_FORMAT",
        label="Log format",
        group=_DIAGNOSTICS,
        description="json for tools, text for reading.",
        kind="choice",
        choices=("json", "text"),
        default_hint="json",
    ),
)

SETTING_DEFINITIONS_BY_NAME: Mapping[str, SettingDefinition] = MappingProxyType(
    {definition.name: definition for definition in SETTING_DEFINITIONS}
)
