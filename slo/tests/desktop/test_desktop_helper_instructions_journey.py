"""Journey tests for the SLO.md tabs' helper operations (114.b.S2 §4.2).

The real ``slo desktop-helper`` runs as a subprocess over pipes against the per-test ``HOME``. The instruction
files are real files under ``$HOME/.slo``, and the prompt check runs Slo's own discovery and prompt builder.
Nothing is patched.
"""

from __future__ import annotations

import base64
from pathlib import Path

from src.agents.slo_agent.project_context.service import ProjectContextDiscovery
from src.agents.slo_agent.prompts import SystemPromptBuilder
from tests.desktop.conftest import DesktopHelperProcess, JsonFrame

_ALWAYS_FOLLOW_TEXT: str = "Never push without running the tests."
_SETTINGS_SECRET: str = "test-settings-secret-4b1d"


def encoded(*, text: str) -> str:
    """Return the base64 wire form of a file's UTF-8 text.

    Args:
        text (str): The file's text.

    Returns:
        str: Base64 of the UTF-8 bytes.
    """
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


async def create_instruction_file(*, desktop_helper: DesktopHelperProcess, path: str, text: str) -> JsonFrame:
    """Send one ``slo_instructions_write`` that creates a file, as the Edit button does for a missing one.

    Args:
        desktop_helper (DesktopHelperProcess): The running helper.
        path (str): ``SLO.md`` or ``ALWAYS_FOLLOW.md``.
        text (str): The new file's text.

    Returns:
        JsonFrame: The response.
    """
    return await desktop_helper.request(
        operation="slo_instructions_write",
        payload={"path": path, "content_base64": encoded(text=text), "precondition": "must_not_exist"},
    )


class TestSloInstructionsJourney:
    """List, create, read, save and confine the node's instruction files over the real wire."""

    async def test_saved_always_follow_prompts_reach_a_new_prompt(
        self, desktop_helper: DesktopHelperProcess, tmp_path: Path
    ) -> None:
        """The tab's file is the one Slo reads: a prompt built after the save holds the text, last."""
        before: JsonFrame = await desktop_helper.request(operation="slo_instructions_list", payload={})
        created: JsonFrame = await create_instruction_file(
            desktop_helper=desktop_helper, path="ALWAYS_FOLLOW.md", text=""
        )
        read: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_read", payload={"path": "ALWAYS_FOLLOW.md"}
        )
        saved: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_write",
            payload={
                "path": "ALWAYS_FOLLOW.md",
                "content_base64": encoded(text=_ALWAYS_FOLLOW_TEXT),
                "precondition": "version_matches",
                "expected_version": read["payload"]["version"],
            },
        )
        stat_frame: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_stat", payload={"paths": ["ALWAYS_FOLLOW.md", "SLO.md"]}
        )
        after: JsonFrame = await desktop_helper.request(operation="slo_instructions_list", payload={})

        always_follow_file: Path = Path.home() / ".slo" / "ALWAYS_FOLLOW.md"
        prompt: str = SystemPromptBuilder.invoke(
            cwd=str(tmp_path), project_context_files=ProjectContextDiscovery.invoke(cwd=str(tmp_path))
        )
        assert before["payload"] == {
            "folder": str((Path.home() / ".slo").resolve()),
            "documents": [
                {"path": "SLO.md", "role": "global", "exists": False},
                {"path": "ALWAYS_FOLLOW.md", "role": "always_follow", "exists": False},
            ],
        }
        assert created["outcome"] == "ok"
        assert saved["outcome"] == "ok"
        assert always_follow_file.read_text(encoding="utf-8") == _ALWAYS_FOLLOW_TEXT
        assert [item["outcome"] for item in stat_frame["payload"]["items"]] == ["ok", "error"]
        assert [document["exists"] for document in after["payload"]["documents"]] == [False, True]
        assert f'<project_instructions path="{always_follow_file}">\n{_ALWAYS_FOLLOW_TEXT}' in prompt

    async def test_saving_over_a_changed_file_is_a_conflict(
        self, desktop_helper: DesktopHelperProcess
    ) -> None:
        """A hand edit after the read wins; the stale save is refused and the file keeps the hand edit."""
        await create_instruction_file(desktop_helper=desktop_helper, path="SLO.md", text="# Mine\n")
        read: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_read", payload={"path": "SLO.md"}
        )
        global_file: Path = Path.home() / ".slo" / "SLO.md"
        global_file.write_text("# Edited by hand\n", encoding="utf-8")

        stale: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_write",
            payload={
                "path": "SLO.md",
                "content_base64": encoded(text="# From the desktop\n"),
                "precondition": "version_matches",
                "expected_version": read["payload"]["version"],
            },
        )

        assert stale["error"]["code"] == "file_changed"
        assert global_file.read_text(encoding="utf-8") == "# Edited by hand\n"

    async def test_no_other_file_of_the_folder_is_served(self, desktop_helper: DesktopHelperProcess) -> None:
        """The settings file, another global file and an escaping path are refused before any read."""
        slo_folder: Path = Path.home() / ".slo"
        slo_folder.mkdir(parents=True, exist_ok=True)
        (slo_folder / "settings.json").write_text(f'{{"secret": "{_SETTINGS_SECRET}"}}', encoding="utf-8")
        (slo_folder / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")

        settings_read: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_read", payload={"path": "settings.json"}
        )
        agents_write: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_write",
            payload={
                "path": "AGENTS.md",
                "content_base64": encoded(text="x"),
                "precondition": "must_not_exist",
            },
        )
        escaping_stat: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_stat", payload={"paths": ["../.slo/settings.json"]}
        )
        foreign_session: JsonFrame = await desktop_helper.request(
            operation="slo_instructions_read", payload={"path": "SLO.md", "session_id": "user_skills"}
        )

        assert [
            frame["error"]["code"] for frame in (settings_read, agents_write, escaping_stat, foreign_session)
        ] == ["invalid_request"] * 4
        assert _SETTINGS_SECRET not in str(settings_read)
        assert (slo_folder / "AGENTS.md").read_text(encoding="utf-8") == "# Agents\n"
