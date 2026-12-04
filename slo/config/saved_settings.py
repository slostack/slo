"""Saved Slo settings: the node's ``settings.json``, applied to every Slo process (114.b.S §2, §4.1).

The desktop settings page writes the file; ``config.cfg`` calls :func:`apply_saved_settings` before it
reads any variable, so the TUI, the desktop helper, session hosts and ``slo run`` all see the saved values.

Precedence: the process environment wins, then the saved file, then Slo's built-in default. The file
never overrides an explicit export, because parents (tests, the scheduler worker, sub-agent launchers)
pass children deliberate values such as a temporary ``SLO_HOME``.

The file lives at a fixed bootstrap place (``$HOME/.slo/settings.json``), not under ``$SLO_HOME``,
because ``SLO_HOME`` is itself a setting. ``SLO_SETTINGS_FILE`` names another file.

Stdlib only: imported first by ``config.cfg``, which ``slo update`` loads in minimal contexts.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, MutableMapping, Optional

from config.settings_catalog import SETTING_DEFINITIONS_BY_NAME, SettingDefinition

__all__ = [
    "SAVED_SETTINGS_FILE_ENV",
    "SAVED_SETTINGS_FORMAT",
    "SavedSettingsApplication",
    "SavedSettingsFile",
    "SavedSettingsSnapshot",
    "apply_saved_settings",
    "saved_settings_path",
]

SAVED_SETTINGS_FILE_ENV: str = "SLO_SETTINGS_FILE"
SAVED_SETTINGS_FORMAT: int = 1
"""``format`` of the JSON document. A reader ignores a file of another format."""
_SAVED_SETTINGS_MAX_BYTES: int = 1_048_576
"""A settings file larger than this is not read: it is not one the desktop wrote."""


@dataclass(frozen=True)
class SavedSettingsSnapshot:
    """The saved values as one read found them, and the revision a writer must name to replace them.

    ``revision`` is the sha256 of the file's bytes, or None when there is no file. ``values`` holds only
    catalog names with valid values; anything else in the file is left out.
    """

    values: Mapping[str, str] = field(default_factory=dict)
    revision: Optional[str] = None


@dataclass(frozen=True)
class SavedSettingsApplication:
    """What one process took from the file: the names whose value came from it, not from its environment."""

    applied_names: frozenset[str] = frozenset()


def saved_settings_path(*, environ: Mapping[str, str]) -> Path:
    """Return where this node's settings file lives.

    Args:
        environ (Mapping[str, str]): The environment to read ``SLO_SETTINGS_FILE`` and ``HOME`` from.

    Returns:
        Path: ``$SLO_SETTINGS_FILE`` when it is an absolute path, else ``$HOME/.slo/settings.json``.
    """
    override: str = environ.get(SAVED_SETTINGS_FILE_ENV, "")
    if override.startswith("/"):
        return Path(override)
    home: str = environ.get("HOME") or str(Path.home())
    return Path(home) / ".slo" / "settings.json"


class SavedSettingsFile:
    """Reads one node's saved settings file. Writing belongs to the desktop helper (``SloSettingsService``)."""

    def __init__(self, *, path: Path) -> None:
        """Name the file; nothing is read yet.

        Args:
            path (Path): The settings file (see :func:`saved_settings_path`).
        """
        self.path: Path = path

    def read_snapshot(self) -> SavedSettingsSnapshot:
        """Read the saved values and the revision of the bytes they came from.

        Never raises: a missing file is an empty snapshot without revision; an unreadable, oversized or
        malformed file is an empty snapshot whose revision is that of its bytes (when they could be read), so a
        writer can still replace it on purpose.

        Returns:
            SavedSettingsSnapshot: The valid catalog values and the revision.
        """
        try:
            with self.path.open("rb") as settings_file:
                content: bytes = settings_file.read(_SAVED_SETTINGS_MAX_BYTES + 1)
        except OSError:
            return SavedSettingsSnapshot()
        revision: str = hashlib.sha256(content).hexdigest()
        if len(content) > _SAVED_SETTINGS_MAX_BYTES:
            return SavedSettingsSnapshot(revision=revision)
        return SavedSettingsSnapshot(values=_valid_values_of(content=content), revision=revision)


def apply_saved_settings(*, environ: MutableMapping[str, str]) -> SavedSettingsApplication:
    """Put each saved value into ``environ`` where the environment does not set that name already.

    WHO: ``config.cfg`` calls it once, at import, before it reads any variable.

    Args:
        environ (MutableMapping[str, str]): The process environment (``os.environ``), changed in place.

    Returns:
        SavedSettingsApplication: The names this call set.
    """
    snapshot: SavedSettingsSnapshot = SavedSettingsFile(path=saved_settings_path(environ=environ)).read_snapshot()
    applied_names: set[str] = set()
    for name, value in snapshot.values.items():
        if name in environ:
            continue
        environ[name] = value
        applied_names.add(name)
    return SavedSettingsApplication(applied_names=frozenset(applied_names))


def _valid_values_of(*, content: bytes) -> dict[str, str]:
    """Return the catalog values of one settings document that Slo can read.

    Args:
        content (bytes): The whole file.

    Returns:
        dict[str, str]: Valid values by name; empty for a document that is not format 1 JSON.
    """
    try:
        document: object = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(document, dict) or document.get("format") != SAVED_SETTINGS_FORMAT:
        return {}
    saved: object = document.get("values")
    if not isinstance(saved, dict):
        return {}
    return {name: value for name, value in saved.items() if _is_loadable(name=name, value=value)}


def _is_loadable(*, name: object, value: object) -> bool:
    """Return whether one saved entry is a catalog setting with a value Slo can read.

    Args:
        name (object): A key of the document's ``values``.
        value (object): Its value.

    Returns:
        bool: True for a catalog name with a valid string value.
    """
    definition: Optional[SettingDefinition] = SETTING_DEFINITIONS_BY_NAME.get(name) if isinstance(name, str) else None
    if definition is None or not isinstance(value, str):
        return False
    try:
        definition.ensure_valid_value(value=value)
    except ValueError:
        return False
    return True
