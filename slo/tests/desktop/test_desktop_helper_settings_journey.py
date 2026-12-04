"""Journey tests for the settings tab's helper operations (114.b.S §5.1).

The real ``slo desktop-helper`` runs as a subprocess over pipes, against the per-test ``HOME`` and
``SLO_HOME``. The saved settings file and the user skills are real files; nothing is patched.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from tests.desktop.conftest import SLO_ROOT, DesktopHelperProcess, JsonFrame

_SECRET_VALUE: str = "test-openrouter-value-7f3a"
"""A fake key; the tests prove it never shows in a read payload or a log."""


def settings_file_path() -> Path:
    """Return the settings file the helper uses: the per-test ``$HOME/.slo/settings.json``.

    Returns:
        Path: The node's settings file.
    """
    return Path(os.environ["HOME"]) / ".slo" / "settings.json"


def setting_row(*, view: dict[str, Any], name: str) -> dict[str, Any]:
    """Return one row of a settings view by its variable name.

    Args:
        view (dict[str, Any]): A ``slo_settings_read`` or ``slo_settings_write`` payload.
        name (str): The variable name.

    Returns:
        dict[str, Any]: The row.
    """
    return next(row for row in view["settings"] if row["name"] == name)


async def save_settings(
    *, desktop_helper: DesktopHelperProcess, revision: Optional[str], changes: list[dict[str, Optional[str]]]
) -> JsonFrame:
    """Send one ``slo_settings_write`` and return the response frame.

    Args:
        desktop_helper (DesktopHelperProcess): The running helper.
        revision (Optional[str]): The revision the page read.
        changes (list[dict[str, Optional[str]]]): Name and value pairs; a None value removes.

    Returns:
        JsonFrame: The response.
    """
    return await desktop_helper.request(
        operation="slo_settings_write", payload={"revision": revision, "changes": changes}
    )


class TestSloSettingsJourney:
    """Read, save, reveal and conflict over the real wire, with the file read back from disk."""

    async def test_saved_values_persist_for_new_slo_processes_and_secrets_stay_hidden(
        self, desktop_helper: DesktopHelperProcess, isolated_slo_home: Path, tmp_path: Path
    ) -> None:
        """Save a folder and a key: the file holds both, a new Slo process sees the folder, reads hide the key."""
        first: JsonFrame = await desktop_helper.request(operation="slo_settings_read", payload={})
        assert first["payload"]["revision"] is None
        assert setting_row(view=first["payload"], name="SLO_HOME")["is_set_by_environment"] is True

        saved: JsonFrame = await save_settings(
            desktop_helper=desktop_helper,
            revision=None,
            changes=[
                {"name": "SLO_KB_DIR", "value": "/kb/from-desktop"},
                {"name": "SLO_OPENROUTER_API_KEY", "value": _SECRET_VALUE},
            ],
        )
        reread: JsonFrame = await desktop_helper.request(operation="slo_settings_read", payload={})
        revealed: JsonFrame = await desktop_helper.request(
            operation="slo_settings_reveal", payload={"name": "SLO_OPENROUTER_API_KEY"}
        )

        document: dict[str, Any] = json.loads(settings_file_path().read_text(encoding="utf-8"))
        assert document == {
            "format": 1,
            "values": {"SLO_KB_DIR": "/kb/from-desktop", "SLO_OPENROUTER_API_KEY": _SECRET_VALUE},
        }
        assert stat.S_IMODE(settings_file_path().stat().st_mode) == 0o600
        assert setting_row(view=saved["payload"], name="SLO_KB_DIR")["saved_value"] == "/kb/from-desktop"
        secret_row: dict[str, Any] = setting_row(view=reread["payload"], name="SLO_OPENROUTER_API_KEY")
        assert secret_row["has_saved_value"] is True
        assert secret_row["saved_value"] is None
        assert _SECRET_VALUE not in json.dumps(reread) + json.dumps(saved)
        assert revealed["payload"] == {"name": "SLO_OPENROUTER_API_KEY", "value": _SECRET_VALUE}
        assert self._kb_dir_of_new_slo_process() == "/kb/from-desktop"
        assert _SECRET_VALUE not in (tmp_path / "helper.stderr").read_text(encoding="utf-8", errors="replace")
        assert _SECRET_VALUE not in self._app_log_text(slo_home=isolated_slo_home)

    async def test_stale_revision_is_refused_and_the_file_is_left_alone(
        self, desktop_helper: DesktopHelperProcess
    ) -> None:
        """A hand edit after the page read makes the save a conflict; the hand edit survives."""
        await save_settings(
            desktop_helper=desktop_helper, revision=None, changes=[{"name": "SLO_LOG_LEVEL", "value": "DEBUG"}]
        )
        read: JsonFrame = await desktop_helper.request(operation="slo_settings_read", payload={})
        settings_file_path().write_text('{"format": 1, "values": {"SLO_LOG_LEVEL": "ERROR"}}', encoding="utf-8")

        refused: JsonFrame = await save_settings(
            desktop_helper=desktop_helper,
            revision=read["payload"]["revision"],
            changes=[{"name": "SLO_LOG_LEVEL", "value": "WARNING"}],
        )

        assert refused["error"]["code"] == "file_changed"
        assert json.loads(settings_file_path().read_text(encoding="utf-8"))["values"] == {"SLO_LOG_LEVEL": "ERROR"}

    async def test_invalid_value_and_unknown_name_write_nothing(self, desktop_helper: DesktopHelperProcess) -> None:
        """A relative folder and a non-catalog name are refused with the label, not the value."""
        relative: JsonFrame = await save_settings(
            desktop_helper=desktop_helper, revision=None, changes=[{"name": "SLO_KB_DIR", "value": "kb/relative"}]
        )
        unknown: JsonFrame = await save_settings(
            desktop_helper=desktop_helper, revision=None, changes=[{"name": "PATH", "value": "/evil"}]
        )

        assert relative["error"] == {
            "code": "invalid_request",
            "message": "Knowledge base folder must be an absolute path.",
        }
        assert unknown["error"]["code"] == "invalid_request"
        assert not settings_file_path().exists()

    async def test_empty_value_removes_the_saved_value(self, desktop_helper: DesktopHelperProcess) -> None:
        """A None value takes the name out of the file, back to Slo's default."""
        first: JsonFrame = await save_settings(
            desktop_helper=desktop_helper, revision=None, changes=[{"name": "SLO_LOG_FORMAT", "value": "text"}]
        )

        removed: JsonFrame = await save_settings(
            desktop_helper=desktop_helper,
            revision=first["payload"]["revision"],
            changes=[{"name": "SLO_LOG_FORMAT", "value": None}],
        )

        assert setting_row(view=removed["payload"], name="SLO_LOG_FORMAT")["has_saved_value"] is False
        assert json.loads(settings_file_path().read_text(encoding="utf-8"))["values"] == {}

    @staticmethod
    def _kb_dir_of_new_slo_process() -> str:
        """Start a fresh interpreter with this test's environment (minus SLO_KB_DIR) and read its KB folder.

        Returns:
            str: ``config.cfg.SLO_KB_DIR`` of that process.
        """
        environment: dict[str, str] = {key: value for key, value in os.environ.items() if key != "SLO_KB_DIR"}
        environment["PYTHONPATH"] = str(SLO_ROOT)
        completed: subprocess.CompletedProcess[str] = subprocess.run(
            [sys.executable, "-c", "import config.cfg as c; print(c.SLO_KB_DIR)"],
            cwd=SLO_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        return completed.stdout.strip()

    @staticmethod
    def _app_log_text(*, slo_home: Path) -> str:
        """Return the helper's app log, or '' when it wrote none.

        Args:
            slo_home (Path): The per-test SLO_HOME.

        Returns:
            str: The log text.
        """
        log_path: Path = slo_home / "logs" / "app.log"
        return log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""


class TestUserSkillsJourney:
    """Create, list, read, edit and confine user skills over the real wire."""

    async def test_create_list_read_and_save_a_skill(
        self, desktop_helper: DesktopHelperProcess, isolated_slo_home: Path
    ) -> None:
        """A new skill gets the template; the editor's read and version-checked write work on it."""
        empty: JsonFrame = await desktop_helper.request(operation="user_skills_list", payload={})
        created: JsonFrame = await desktop_helper.request(
            operation="user_skill_create",
            payload={"slug": "team-pr-descriptions", "description": "Write PR descriptions in our format."},
        )
        listed: JsonFrame = await desktop_helper.request(operation="user_skills_list", payload={})
        read: JsonFrame = await desktop_helper.request(
            operation="user_skills_read", payload={"path": "team-pr-descriptions/SKILL.md"}
        )
        new_text: bytes = base64.b64decode(read["payload"]["chunk_base64"]) + b"\nAlways link the issue.\n"
        written: JsonFrame = await desktop_helper.request(
            operation="user_skills_write",
            payload={
                "path": "team-pr-descriptions/SKILL.md",
                "content_base64": base64.b64encode(new_text).decode("ascii"),
                "precondition": "version_matches",
                "expected_version": read["payload"]["version"],
            },
        )
        stat_frame: JsonFrame = await desktop_helper.request(
            operation="user_skills_stat", payload={"paths": ["team-pr-descriptions/SKILL.md"]}
        )
        directory: JsonFrame = await desktop_helper.request(
            operation="user_skills_list_directory", payload={"directory": ""}
        )
        index: JsonFrame = await desktop_helper.request(operation="user_skills_list_files", payload={})

        skill_file: Path = isolated_slo_home / "user_skills" / "team-pr-descriptions" / "SKILL.md"
        assert empty["payload"]["skills"] == []
        assert empty["payload"]["folder"] == str((isolated_slo_home / "user_skills").resolve())
        assert created["payload"]["path"] == "team-pr-descriptions/SKILL.md"
        assert listed["payload"]["skills"] == [
            {
                "slug": "team-pr-descriptions",
                "path": "team-pr-descriptions/SKILL.md",
                "name": "team-pr-descriptions",
                "description": "Write PR descriptions in our format.",
            }
        ]
        assert skill_file.read_bytes() == new_text
        assert new_text.startswith(b"---\nname: team-pr-descriptions\n")
        assert written["outcome"] == "ok"
        assert stat_frame["payload"]["items"][0]["outcome"] == "ok"
        assert [entry["name"] for entry in directory["payload"]["entries"]] == ["team-pr-descriptions"]
        assert index["payload"]["paths"] == ["team-pr-descriptions/SKILL.md"]

    async def test_skill_without_front_matter_is_listed_by_its_folder(
        self, desktop_helper: DesktopHelperProcess, isolated_slo_home: Path
    ) -> None:
        """A hand-made SKILL.md without front matter still shows, named after its folder."""
        folder: Path = isolated_slo_home / "user_skills" / "notes"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("# Just notes\n", encoding="utf-8")

        listed: JsonFrame = await desktop_helper.request(operation="user_skills_list", payload={})

        assert listed["payload"]["skills"] == [
            {"slug": "notes", "path": "notes/SKILL.md", "name": "notes", "description": ""}
        ]

    async def test_refusals_keep_skills_confined_and_unique(
        self, desktop_helper: DesktopHelperProcess, isolated_slo_home: Path
    ) -> None:
        """An escaping path, an existing slug, a bad slug and a foreign session id are each refused."""
        (isolated_slo_home / "secret.txt").write_text("outside", encoding="utf-8")
        await desktop_helper.request(
            operation="user_skill_create", payload={"slug": "review", "description": "Review code."}
        )

        escaping: JsonFrame = await desktop_helper.request(
            operation="user_skills_read", payload={"path": "../secret.txt"}
        )
        duplicate: JsonFrame = await desktop_helper.request(
            operation="user_skill_create", payload={"slug": "review", "description": "Again."}
        )
        bad_slug: JsonFrame = await desktop_helper.request(
            operation="user_skill_create", payload={"slug": "../Review", "description": "Bad."}
        )
        foreign_session: JsonFrame = await desktop_helper.request(
            operation="user_skills_read", payload={"path": "review/SKILL.md", "session_id": "other"}
        )

        assert escaping["error"]["code"] == "path_outside_worktree"
        assert duplicate["error"] == {"code": "user_skill_exists", "message": "A skill named review already exists."}
        assert bad_slug["error"]["code"] == "invalid_request"
        assert foreign_session["error"]["code"] == "invalid_request"
