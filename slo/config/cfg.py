import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from config.saved_settings import SavedSettingsApplication, apply_saved_settings
from config.timeout_resolver import positive_float_env

__all__ = [
    "cfg",
    "__cfg__",
    "is_dev",
    "is_test",
    "is_staging",
    "resolve_user_skills_dir",
    "SAVED_SETTINGS",
    "USER_SKILLS_DIR",
    "USER_WORKFLOWS_DIR",
]

# 114.b.S: the node's saved settings (``~/.slo/settings.json``) fill the names this process's environment
# leaves unset. It runs first, so every value below, and every later ``os.environ`` read, sees them.
SAVED_SETTINGS: SavedSettingsApplication = apply_saved_settings(environ=os.environ)

env = os.environ.get("SLO_ENV", "development")


def openrouter_api_key() -> Optional[str]:
    """Read the OpenRouter key at operation time without changing nonempty secrets.

    Returns:
        Optional[str]: The current key, ``None`` for an empty variable.

    Raises:
        ValueError: The variable contains whitespace only.
    """
    value: Optional[str] = os.environ.get("SLO_OPENROUTER_API_KEY")
    if not value:
        return None
    if not value.strip():
        raise ValueError("SLO_OPENROUTER_API_KEY must not contain only whitespace.")
    return value


def is_dev() -> bool:
    return env == "development"


def is_test() -> bool:
    return env == "test"


def is_staging() -> bool:
    return env == "staging"


APP_NAME = os.environ.get("SLO_APP_NAME", "slo")
APP_DIR = os.environ.get("SLO_APP_DIR", None)
LOG_FORMAT = os.environ.get("SLO_LOG_FORMAT", "json")
LOG_LEVEL: str = os.environ.get("SLO_LOG_LEVEL", "INFO").strip().upper()

# Provider keys
ANTHROPIC_API_KEY = os.environ.get("SLO_ANTHROPIC_API_KEY", None)
OPENAI_API_KEY = os.environ.get("SLO_OPENAI_API_KEY", None)
KIMI_FOR_CODING_API_KEY = os.environ.get("SLO_KIMI_FOR_CODING_API_KEY", None)
OPENROUTER_API_KEY = os.environ.get("SLO_OPENROUTER_API_KEY", None)
DEFAULT_MODEL_NAME = os.environ.get("SLO_DEFAULT_MODEL_NAME", "gpt-5.4")

# Atlassian / Jira / Confluence integration
ATLASSIAN_API_TOKEN: Optional[str] = os.environ.get("SLO_ATLASSIAN_API_TOKEN")
ATLASSIAN_EMAIL: Optional[str] = os.environ.get("SLO_ATLASSIAN_EMAIL")
ATLASSIAN_SITE_URL: Optional[str] = os.environ.get("SLO_ATLASSIAN_SITE_URL")
_ATLASSIAN_TIMEOUT_RAW: Optional[str] = os.environ.get("SLO_ATLASSIAN_TIMEOUT_SECONDS")
ATLASSIAN_TIMEOUT_SECONDS: Optional[int] = int(_ATLASSIAN_TIMEOUT_RAW) if _ATLASSIAN_TIMEOUT_RAW else None

# Integration connector store root and env-credential preference
CONNECTORS_DIR: Optional[str] = os.environ.get("SLO_CONNECTORS_DIR")
CONNECTOR_PREFER_ENV: bool = os.environ.get("SLO_CONNECTOR_PREFER_ENV", "").strip() == "1"

# Debug / development tooling (debugpy remote-attach)
DEBUGPY: Optional[str] = os.environ.get("SLO_DEBUGPY")
DEBUGPY_PORT: int = int(os.environ.get("SLO_DEBUGPY_PORT", "5678"))

# Deploy / update credentials (consumed by ``slo update``). The public install.sh
# names are SLO_USERNAME / SLO_TOKEN; the internal aliases are preferred when both
# are present.
DEPLOY_TOKEN: Optional[str] = os.environ.get("SLO_DEPLOY_TOKEN") or os.environ.get("SLO_TOKEN")
DEPLOY_TOKEN_USERNAME: Optional[str] = os.environ.get("SLO_DEPLOY_TOKEN_USERNAME") or os.environ.get(
    "SLO_USERNAME"
)

# GitHub integration
GITHUB_API_BASE_URL: Optional[str] = os.environ.get("SLO_GITHUB_API_BASE_URL")
_GITHUB_TIMEOUT_RAW: Optional[str] = os.environ.get("SLO_GITHUB_TIMEOUT_SECONDS")
GITHUB_TIMEOUT_SECONDS: Optional[int] = int(_GITHUB_TIMEOUT_RAW) if _GITHUB_TIMEOUT_RAW else None
GITHUB_TOKEN: Optional[str] = (
    os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or os.environ.get("SLO_GITHUB_TOKEN")
)

# GitLab integration
GITLAB_API_BASE_URL: Optional[str] = os.environ.get("SLO_GITLAB_API_BASE_URL")
_GITLAB_TIMEOUT_RAW: Optional[str] = os.environ.get("SLO_GITLAB_TIMEOUT_SECONDS")
GITLAB_TIMEOUT_SECONDS: Optional[int] = int(_GITLAB_TIMEOUT_RAW) if _GITLAB_TIMEOUT_RAW else None
GITLAB_TOKEN: Optional[str] = (
    os.environ.get("GITLAB_TOKEN") or os.environ.get("GLAB_TOKEN") or os.environ.get("SLO_GITLAB_TOKEN")
)

# OAuth callback host (used by both Anthropic and OpenAI Codex provider flows)
OAUTH_CALLBACK_HOST: str = os.environ.get("SLO_OAUTH_CALLBACK_HOST", "127.0.0.1")

# User preferences file override
PREFERENCES_FILE: Optional[str] = os.environ.get("SLO_PREFERENCES_FILE")

# Python / pyenv version (used by ``slo update`` installer)
PYENV_ROOT: Optional[str] = os.environ.get("PYENV_ROOT")
PYTHON_VERSION: Optional[str] = os.environ.get("SLO_PYTHON_VERSION")

# Schedules store root override. Since the V2 scheduler (111) the directory holds
# the single `schedules.db` database; the name is kept for continuity.
SCHEDULES_DIR: Optional[str] = os.environ.get("SLO_SCHEDULES_DIR")

# Model catalog override file path override
MODEL_CATALOG_OVERRIDES_FILE: Optional[str] = os.environ.get("SLO_MODEL_CATALOG_OVERRIDES_FILE")


# Session identity (headless runner pin; empty string means "assign a fresh id")
SESSION_ID: str = os.environ.get("SLO_SESSION_ID", "").strip()

# Sub-agent pool concurrency caps
SUBAGENT_MAX_CONCURRENCY: int = int(os.environ.get("SLO_SUBAGENT_MAX_CONCURRENCY", "6"))
SUBAGENT_MAX_TASKS: int = int(os.environ.get("SLO_SUBAGENT_MAX_TASKS", "8"))

# Sub-agent / orchestrator timeout values
STREAM_INACTIVITY_TIMEOUT_SECONDS: float = positive_float_env(
    primary_name="SLO_STREAM_INACTIVITY_TIMEOUT_SECONDS",
    default=10800.0,
)
SUBAGENT_TERMINATE_GRACE_SECONDS: float = positive_float_env(
    primary_name="SLO_SUBAGENT_TERMINATE_GRACE_SECONDS",
    default=5.0,
)
SUBAGENT_INACTIVITY_TIMEOUT_SECONDS: float = positive_float_env(
    primary_name="SLO_SUBAGENT_INACTIVITY_TIMEOUT_SECONDS",
    alias_name="SLO_SUBAGENT_INACTIVITY_TIMEOUT",
    default=7200.0,
)

# Visualizer polling cadence
VISUALIZER_REFRESH_SECONDS: float = positive_float_env(
    primary_name="SLO_VISUALIZER_REFRESH_SECONDS",
    default=2.0,
)

# Auto-launch the workflow visualizer in a separate terminal window when the
# TUI orchestrator spawns its first sub-agent. On by default; set
# ``SLO_AUTO_VISUALIZE=0`` to opt out and rely on the manual ``slo visualize``
# command instead.
AUTO_VISUALIZE: bool = os.environ.get("SLO_AUTO_VISUALIZE", "1").strip() not in ("0", "false", "no", "")

# Detached workflow controls (spec 57).
DETACHED_WORKFLOWS: bool = os.environ.get("SLO_DETACHED_WORKFLOWS", "1").strip() not in (
    "0",
    "false",
    "no",
    "",
)
_DEFAULT_MAX_DETACHED_WORKFLOWS: int = 20
_MAX_DETACHED_WORKFLOWS_RAW: str = os.environ.get(
    "SLO_MAX_DETACHED_WORKFLOWS", str(_DEFAULT_MAX_DETACHED_WORKFLOWS)
).strip()
try:
    MAX_DETACHED_WORKFLOWS: int = max(1, int(_MAX_DETACHED_WORKFLOWS_RAW))
except ValueError:
    MAX_DETACHED_WORKFLOWS = _DEFAULT_MAX_DETACHED_WORKFLOWS

# Optional terminal-emulator override for the auto-launched visualizer window.
# macOS accepts an application name (``Terminal`` or ``iTerm``); Linux accepts
# a terminal-emulator executable (``gnome-terminal``, ``konsole``, ``xterm``, …).
# When unset the launcher probes a platform-specific default list.
VISUALIZER_TERMINAL_APP: Optional[str] = os.environ.get("SLO_VISUALIZER_TERMINAL_APP") or None

# Tool defaults
TOOL_BASE_DIR = os.environ.get("SLO_TOOL_BASE_DIR", os.getcwd())

# Authentication storage (02.b.1). ``SLO_HOME`` is the persistent root used by
# the installer; ``SLO_AUTH_FILE`` is where ``CredentialStore`` reads and writes.
SLO_HOME = Path(os.environ.get("SLO_HOME", str(Path.home() / ".slo")))
SLO_AUTH_FILE = Path(
    os.environ.get(
        "SLO_AUTH_FILE",
        str(SLO_HOME / "global" / "authentication.json"),
    )
)

# OAuth flow timeout (02.b.3). Seconds the ``_CallbackServer`` will wait for
# the browser-side redirect before raising ``OAuthTimeoutError``.
SLO_OAUTH_TIMEOUT_SECONDS = int(os.environ.get("SLO_OAUTH_TIMEOUT_SECONDS", "60"))
SLO_OAUTH_MANUAL_TIMEOUT_SECONDS = int(os.environ.get("SLO_OAUTH_MANUAL_TIMEOUT_SECONDS", "900"))
SLO_OAUTH_DEVICE_TIMEOUT_SECONDS = int(os.environ.get("SLO_OAUTH_DEVICE_TIMEOUT_SECONDS", "900"))


# Skills + Knowledge Base (01.l + 01.n)
# SKILLS_DIR is the absolute path to the committed skills/ directory. The
# system prompt references the index at ``<SKILLS_DIR>/INDEX.md``; the agent
# reads it on demand via the ``read`` tool — there is no runtime injection.
def _is_populated_skills_tree(*, candidate: Path) -> bool:
    """Return whether ``candidate`` looks like a real skills tree.

    A bare directory is not enough: a leftover empty ``~/.slo/skills`` from an
    older install would otherwise shadow the tree that ships inside the wheel
    and silently start the agent with zero vendored skills. ``INDEX.md`` is the
    marker because the system prompt points the agent at it.

    Args:
        candidate (Path): Directory to test.

    Returns:
        bool: True when ``candidate/INDEX.md`` is a file.
    """
    return (candidate / "INDEX.md").is_file()


@dataclass(frozen=True)
class ResolvedDirectory:
    """An absolute directory and the setting that supplied it.

    ``source`` is written for the system prompt (e.g. ``"`SLO_SKILLS_DIR`"``)
    so the agent can tell the user which setting to change when the directory
    turns out to be wrong.
    """

    path: str
    source: str


def _current_slo_home() -> Path:
    """Return ``$SLO_HOME``, or ``~/.slo`` when it is unset or empty.

    Read at call time rather than from the module constant so resolution
    follows the environment the caller (or a test) sets.

    Returns:
        Path: The Slo runtime home.
    """
    return Path(os.environ.get("SLO_HOME") or str(Path.home() / ".slo"))


def _resolve_skills_location() -> ResolvedDirectory:
    """Pick the skills directory by precedence (sub-spec 01.n §5.4).

    Order:
        1. ``$SLO_SKILLS_DIR`` if set and non-empty (explicit override; honoured
           verbatim so a wrong value surfaces as a loud missing-directory error
           rather than being silently swapped for a different tree).
        2. ``$SLO_HOME/skills`` when it is a populated skills tree (operator
           override / legacy clone install).
        3. The ``skills/`` directory alongside this file — ``site-packages/``
           for a pipx install (shipped via ``[tool.poetry] include``) and the
           repo root for a dev clone.

    Candidates 2 and 3 must satisfy ``_is_populated_skills_tree``; an empty or
    stale directory falls through to the next candidate instead of winning.

    Returns:
        ResolvedDirectory: Absolute path and its source. Never ``None`` — falls
        through to the package-adjacent path even when nothing validates, so
        misconfiguration surfaces as "FileNotFoundError when reading INDEX.md"
        rather than a silent None. ``SkillsLoader.load_merged`` logs the
        zero-skill case.
    """
    override = os.environ.get("SLO_SKILLS_DIR")
    if override:
        return ResolvedDirectory(path=os.path.abspath(override), source="`SLO_SKILLS_DIR`")

    installed = _current_slo_home() / "skills"
    if _is_populated_skills_tree(candidate=installed):
        return ResolvedDirectory(path=str(installed), source="`$SLO_HOME/skills`")

    packaged = Path(__file__).resolve().parent.parent / "skills"
    return ResolvedDirectory(path=str(packaged), source="the installed slo package")


def _resolve_skills_dir() -> str:
    """Return the resolved skills directory path (see ``_resolve_skills_location``).

    Returns:
        str: Absolute skills directory path.
    """
    return _resolve_skills_location().path


def _resolve_kb_location() -> ResolvedDirectory:
    """Pick the knowledge-base directory by precedence.

    Order:
        1. ``$SLO_KB_DIR`` (canonical).
        2. ``$KB_DIR`` (accepted fallback alias).
        3. ``$SLO_HOME/KnowledgeBase/KB`` (the Slo default).

    Empty values count as unset. A value that points at a file (for example
    ``.../KB/Welcome.md``) resolves to the file's directory. Resolution never
    touches the filesystem beyond that check: the directory may not exist,
    and the ``locate-knowledge-base`` skill decides what to do then.

    Returns:
        ResolvedDirectory: Absolute path and its source.
    """
    for name in ("SLO_KB_DIR", "KB_DIR"):
        value = os.environ.get(name)
        if value:
            candidate = Path(os.path.abspath(os.path.expanduser(value)))
            directory = candidate.parent if candidate.is_file() else candidate
            return ResolvedDirectory(path=str(directory), source=f"`{name}`")
    return ResolvedDirectory(
        path=str(_current_slo_home() / "KnowledgeBase" / "KB"),
        source="the default `$SLO_HOME/KnowledgeBase/KB`",
    )


SKILLS_LOCATION: ResolvedDirectory = _resolve_skills_location()
SKILLS_DIR: str = SKILLS_LOCATION.path

def resolve_user_skills_dir() -> Path:
    """Return the user skills folder: ``$SLO_USER_SKILLS_DIR``, else ``$SLO_HOME/user_skills``.

    Read at call time, like ``_current_slo_home``, so the desktop helper and tests follow the environment
    they run in. The folder may not exist.

    Returns:
        Path: The user skills folder.
    """
    return Path(os.environ.get("SLO_USER_SKILLS_DIR") or str(_current_slo_home() / "user_skills"))


# User-defined skills and workflows (spec 29).
# These directories are created on first write by the creation skills;
# their absence at session start is not an error.
USER_SKILLS_DIR: str = str(resolve_user_skills_dir())
USER_WORKFLOWS_DIR: str = os.environ.get(
    "SLO_USER_WORKFLOWS_DIR",
    str(SLO_HOME / "user_workflows"),
)

# SLO_KB_DIR is the local one-way mirror of the canonical knowledge base.
# Slo reads and writes only this path. It is always resolved (see
# ``_resolve_kb_location``) but may not exist; the system prompt tells the
# agent how to locate or offer to create it.
KB_LOCATION: ResolvedDirectory = _resolve_kb_location()
SLO_KB_DIR: str = KB_LOCATION.path
# SLO_KB_SOURCE is the canonical KB path that ``make kb-snapshot`` mirrors from.
SLO_KB_SOURCE = os.environ.get("SLO_KB_SOURCE", None)

__cfg__: dict[str, str | None] = {
    "AUTO_VISUALIZE": "1" if AUTO_VISUALIZE else "0",
    "DETACHED_WORKFLOWS": "1" if DETACHED_WORKFLOWS else "0",
    "ANTHROPIC_API_KEY": ANTHROPIC_API_KEY,
    "APP_DIR": APP_DIR,
    "APP_NAME": APP_NAME,
    "ATLASSIAN_API_TOKEN": ATLASSIAN_API_TOKEN,
    "ATLASSIAN_EMAIL": ATLASSIAN_EMAIL,
    "ATLASSIAN_SITE_URL": ATLASSIAN_SITE_URL,
    "ATLASSIAN_TIMEOUT_SECONDS": (
        str(ATLASSIAN_TIMEOUT_SECONDS) if ATLASSIAN_TIMEOUT_SECONDS is not None else None
    ),
    "CONNECTORS_DIR": CONNECTORS_DIR,
    "CONNECTOR_PREFER_ENV": "1" if CONNECTOR_PREFER_ENV else "0",
    "DEBUGPY": DEBUGPY,
    "DEBUGPY_PORT": str(DEBUGPY_PORT),
    # Read the environment at call time; an absent bridge flag enables discovery.
    "SLO_CLAUDE_BRIDGE_ENABLED": "1",
    "DEFAULT_MODEL_NAME": DEFAULT_MODEL_NAME,
    "DEPLOY_TOKEN": DEPLOY_TOKEN,
    "DEPLOY_TOKEN_USERNAME": DEPLOY_TOKEN_USERNAME,
    "ENV": env,
    "GITHUB_API_BASE_URL": GITHUB_API_BASE_URL,
    "GITHUB_TIMEOUT_SECONDS": str(GITHUB_TIMEOUT_SECONDS) if GITHUB_TIMEOUT_SECONDS is not None else None,
    # GITHUB_TOKEN is intentionally absent: resolved purely via os.environ so
    # monkeypatch.delenv("GITHUB_TOKEN") works correctly in tests.
    "GITLAB_API_BASE_URL": GITLAB_API_BASE_URL,
    "GITLAB_TIMEOUT_SECONDS": str(GITLAB_TIMEOUT_SECONDS) if GITLAB_TIMEOUT_SECONDS is not None else None,
    # GITLAB_TOKEN is intentionally absent: same reason as GITHUB_TOKEN above.
    "KIMI_FOR_CODING_API_KEY": KIMI_FOR_CODING_API_KEY,
    "MODEL_CATALOG_OVERRIDES_FILE": MODEL_CATALOG_OVERRIDES_FILE,
    "MAX_DETACHED_WORKFLOWS": str(MAX_DETACHED_WORKFLOWS),
    "LOG_FORMAT": LOG_FORMAT,
    "LOG_LEVEL": LOG_LEVEL,
    "OAUTH_CALLBACK_HOST": OAUTH_CALLBACK_HOST,
    "OPENAI_API_KEY": OPENAI_API_KEY,
    "OPENROUTER_API_KEY": OPENROUTER_API_KEY,
    "PREFERENCES_FILE": PREFERENCES_FILE,
    "PYENV_ROOT": PYENV_ROOT,
    "PYTHON_VERSION": PYTHON_VERSION,
    "SCHEDULES_DIR": SCHEDULES_DIR,
    "SESSION_ID": SESSION_ID,
    "SKILLS_DIR": SKILLS_DIR,
    "SLO_AUTH_FILE": str(SLO_AUTH_FILE),
    "SLO_HOME": str(SLO_HOME),
    "SLO_KB_DIR": SLO_KB_DIR,
    "SLO_KB_SOURCE": SLO_KB_SOURCE,
    "SLO_OAUTH_TIMEOUT_SECONDS": str(SLO_OAUTH_TIMEOUT_SECONDS),
    "SLO_OAUTH_MANUAL_TIMEOUT_SECONDS": str(SLO_OAUTH_MANUAL_TIMEOUT_SECONDS),
    "SLO_OAUTH_DEVICE_TIMEOUT_SECONDS": str(SLO_OAUTH_DEVICE_TIMEOUT_SECONDS),
    "SLO_STREAM_INACTIVITY_TIMEOUT_SECONDS": str(STREAM_INACTIVITY_TIMEOUT_SECONDS),
    "SUBAGENT_INACTIVITY_TIMEOUT_SECONDS": str(SUBAGENT_INACTIVITY_TIMEOUT_SECONDS),
    "SUBAGENT_MAX_CONCURRENCY": str(SUBAGENT_MAX_CONCURRENCY),
    "SUBAGENT_MAX_TASKS": str(SUBAGENT_MAX_TASKS),
    "SUBAGENT_TERMINATE_GRACE_SECONDS": str(SUBAGENT_TERMINATE_GRACE_SECONDS),
    "TOOL_BASE_DIR": TOOL_BASE_DIR,
    "USER_SKILLS_DIR": USER_SKILLS_DIR,
    "USER_WORKFLOWS_DIR": USER_WORKFLOWS_DIR,
    "VISUALIZER_REFRESH_SECONDS": str(VISUALIZER_REFRESH_SECONDS),
    "VISUALIZER_TERMINAL_APP": VISUALIZER_TERMINAL_APP,
}


def cfg(key: str) -> str | None:
    """Return the configured value for ``key``.

    Checks ``os.environ`` first so test-time ``monkeypatch.setenv`` /
    ``monkeypatch.delenv`` overrides are respected, then falls back to
    the pre-loaded ``__cfg__`` dict for short-name aliases (e.g.
    ``"DEFAULT_MODEL_NAME"`` → ``SLO_DEFAULT_MODEL_NAME``).

    Keys that are NOT in ``__cfg__`` (e.g. ``GITHUB_TOKEN``,
    ``GITLAB_TOKEN``) are resolved purely from ``os.environ`` so that
    ``monkeypatch.delenv`` removes them completely.
    """
    env_val = os.environ.get(key)
    if env_val is not None:
        return env_val
    return __cfg__.get(key)
