"""Saved settings reach Slo processes (114.b.S §4.1, §11).

The desktop writes ``~/.slo/settings.json`` on a node; every Slo process started afterwards applies
it at ``config.cfg`` import, below its own environment. Files are real; the process test starts a
real Python interpreter that imports ``config.cfg``.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from config.saved_settings import (
    SAVED_SETTINGS_FILE_ENV,
    SavedSettingsApplication,
    SavedSettingsFile,
    SavedSettingsSnapshot,
    apply_saved_settings,
    saved_settings_path,
)
from config.settings_catalog import SETTING_DEFINITIONS_BY_NAME, SettingDefinition

SLO_ROOT: Path = Path(__file__).resolve().parents[2]


def write_settings(*, path: Path, values: dict[str, object]) -> None:
    """Write a settings file the way the desktop does (format 1).

    Args:
        path (Path): File to write.
        values (dict[str, object]): Saved values; non-strings test the loader's tolerance.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": 1, "values": values}), encoding="utf-8")


class TestSavedSettingsPath:
    """Where the file lives: a fixed bootstrap place, not under SLO_HOME."""

    def test_default_is_under_home_dot_slo(self, tmp_path: Path) -> None:
        """Without an override the file is ``$HOME/.slo/settings.json``, whatever SLO_HOME says."""
        path: Path = saved_settings_path(environ={"HOME": str(tmp_path), "SLO_HOME": "/elsewhere"})

        assert path == tmp_path / ".slo" / "settings.json"

    def test_absolute_override_wins(self, tmp_path: Path) -> None:
        """``SLO_SETTINGS_FILE`` names another file."""
        override: Path = tmp_path / "custom.json"

        path: Path = saved_settings_path(environ={"HOME": "/h", SAVED_SETTINGS_FILE_ENV: str(override)})

        assert path == override


class TestApplySavedSettings:
    """The loader fills names the environment leaves unset and nothing else."""

    def test_saved_value_is_applied_where_the_environment_is_unset(self, tmp_path: Path) -> None:
        """A saved SLO_KB_DIR becomes part of the environment and is reported as applied."""
        write_settings(path=tmp_path / ".slo" / "settings.json", values={"SLO_KB_DIR": "/kb/saved"})
        environ: dict[str, str] = {"HOME": str(tmp_path)}

        application: SavedSettingsApplication = apply_saved_settings(environ=environ)

        assert environ["SLO_KB_DIR"] == "/kb/saved"
        assert application.applied_names == frozenset({"SLO_KB_DIR"})

    def test_environment_value_wins_over_the_saved_value(self, tmp_path: Path) -> None:
        """An explicit export (a test, a parent process) is never overridden by the file."""
        write_settings(path=tmp_path / ".slo" / "settings.json", values={"SLO_HOME": "/saved/home"})
        environ: dict[str, str] = {"HOME": str(tmp_path), "SLO_HOME": "/explicit/home"}

        application: SavedSettingsApplication = apply_saved_settings(environ=environ)

        assert environ["SLO_HOME"] == "/explicit/home"
        assert application.applied_names == frozenset()

    def test_unknown_names_and_invalid_values_are_ignored(self, tmp_path: Path) -> None:
        """Only catalog names with valid values load, so the file cannot set PATH or break start."""
        write_settings(
            path=tmp_path / ".slo" / "settings.json",
            values={"PATH": "/evil", "SLO_KB_DIR": "relative/kb", "SLO_SUBAGENT_MAX_TASKS": 3, "SLO_LOG_LEVEL": "DEBUG"},
        )
        environ: dict[str, str] = {"HOME": str(tmp_path)}

        apply_saved_settings(environ=environ)

        assert environ == {"HOME": str(tmp_path), "SLO_LOG_LEVEL": "DEBUG"}

    @pytest.mark.parametrize("content", ["{not json", '["a list"]', '{"format": 1, "values": []}'])
    def test_malformed_file_applies_nothing(self, tmp_path: Path, content: str) -> None:
        """A broken file is skipped, never raised: Slo must still start."""
        settings_file: Path = tmp_path / ".slo" / "settings.json"
        settings_file.parent.mkdir(parents=True)
        settings_file.write_text(content, encoding="utf-8")
        environ: dict[str, str] = {"HOME": str(tmp_path)}

        application: SavedSettingsApplication = apply_saved_settings(environ=environ)

        assert application.applied_names == frozenset()
        assert environ == {"HOME": str(tmp_path)}


class TestSavedSettingsSnapshot:
    """The snapshot carries the values and the revision the desktop writes against."""

    def test_missing_file_has_no_revision(self, tmp_path: Path) -> None:
        """An absent file reads as no values and revision None."""
        snapshot: SavedSettingsSnapshot = SavedSettingsFile(path=tmp_path / "settings.json").read_snapshot()

        assert snapshot.values == {}
        assert snapshot.revision is None

    def test_revision_is_the_sha256_of_the_bytes(self, tmp_path: Path) -> None:
        """Any byte change gives another revision, so a hand edit is a conflict for the desktop."""
        settings_file: Path = tmp_path / "settings.json"
        write_settings(path=settings_file, values={"SLO_KB_DIR": "/kb"})

        snapshot: SavedSettingsSnapshot = SavedSettingsFile(path=settings_file).read_snapshot()

        assert snapshot.revision == hashlib.sha256(settings_file.read_bytes()).hexdigest()
        assert snapshot.values == {"SLO_KB_DIR": "/kb"}


class TestSettingDefinitions:
    """Each kind refuses what Slo cannot read, with a message that never repeats the value."""

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("SLO_KB_DIR", "relative/kb"),
            ("SLO_SUBAGENT_MAX_TASKS", "three"),
            ("SLO_STREAM_INACTIVITY_TIMEOUT_SECONDS", "-1"),
            ("SLO_AUTO_VISUALIZE", "yes"),
            ("SLO_LOG_LEVEL", "LOUD"),
            ("SLO_DEFAULT_MODEL_NAME", "line\nbreak"),
            ("SLO_DEFAULT_MODEL_NAME", ""),
        ],
    )
    def test_invalid_value_is_refused_without_echoing_it(self, name: str, value: str) -> None:
        """A wrong value raises ValueError naming the setting's label only."""
        definition: SettingDefinition = SETTING_DEFINITIONS_BY_NAME[name]

        with pytest.raises(ValueError) as refusal:
            definition.ensure_valid_value(value=value)

        assert definition.label in str(refusal.value)
        assert value == "" or value not in str(refusal.value)

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("SLO_KB_DIR", "/Users/me/KB"),
            ("SLO_SUBAGENT_MAX_TASKS", "12"),
            ("SLO_STREAM_INACTIVITY_TIMEOUT_SECONDS", "90.5"),
            ("SLO_AUTO_VISUALIZE", "0"),
            ("SLO_LOG_LEVEL", "WARNING"),
            ("SLO_OPENROUTER_API_KEY", "test-key-value"),
        ],
    )
    def test_valid_value_is_accepted(self, name: str, value: str) -> None:
        """A value Slo reads correctly passes."""
        SETTING_DEFINITIONS_BY_NAME[name].ensure_valid_value(value=value)

    def test_requested_folders_and_api_keys_are_in_the_catalog(self) -> None:
        """The request names SLO_HOME, SLO_KB_DIR and SLO_SKILLS_DIR; provider keys are secrets."""
        assert {"SLO_HOME", "SLO_KB_DIR", "SLO_SKILLS_DIR", "SLO_USER_SKILLS_DIR"} <= set(SETTING_DEFINITIONS_BY_NAME)
        assert SETTING_DEFINITIONS_BY_NAME["SLO_OPENROUTER_API_KEY"].is_secret
        assert not SETTING_DEFINITIONS_BY_NAME["SLO_KB_DIR"].is_secret


class TestNewSloProcess:
    """The whole point: a value saved on the node is in the environment of the next Slo process."""

    def test_saved_value_is_in_a_new_process_environment(self, tmp_path: Path) -> None:
        """A fresh interpreter importing config.cfg sees the saved KB folder in os.environ and cfg."""
        home: Path = tmp_path / "home"
        write_settings(path=home / ".slo" / "settings.json", values={"SLO_KB_DIR": "/kb/from-desktop"})
        environment: dict[str, str] = {
            key: value for key, value in os.environ.items() if key not in {"SLO_KB_DIR", "KB_DIR"}
        }
        environment.update({"HOME": str(home), "PYTHONPATH": str(SLO_ROOT)})
        environment.pop(SAVED_SETTINGS_FILE_ENV, None)

        completed: subprocess.CompletedProcess[str] = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os, config.cfg as c; print(os.environ['SLO_KB_DIR']); print(c.SLO_KB_DIR)",
            ],
            cwd=SLO_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )

        assert completed.stdout.splitlines() == ["/kb/from-desktop", "/kb/from-desktop"]
