"""The node's global instructions reach every prompt (114.b.S2 §4.1).

Real files under the per-test ``HOME`` (the root conftest gives each test its own), the real discovery walk and
the real prompt builder. Nothing is patched.
"""

from __future__ import annotations

from pathlib import Path

from src.agents.slo_agent.project_context.dao import ContextFileEntryDAO
from src.agents.slo_agent.project_context.service import (
    ALWAYS_FOLLOW_FILE_NAME,
    GLOBAL_INSTRUCTIONS_FILE_NAME,
    ProjectContextDiscovery,
)
from src.agents.slo_agent.prompts import SystemPromptBuilder

_ALWAYS_FOLLOW_TEXT: str = "Always answer in British English."
_PROJECT_TEXT: str = "Run the project's own test command."


def write_instruction(*, folder: Path, name: str, text: str) -> Path:
    """Write one instruction file, creating its folder.

    Args:
        folder (Path): The folder to write into.
        name (str): The file name.
        text (str): The file's text.

    Returns:
        Path: The written file.
    """
    folder.mkdir(parents=True, exist_ok=True)
    instruction_file: Path = folder / name
    instruction_file.write_text(text, encoding="utf-8")
    return instruction_file


def build_project(*, tmp_path: Path) -> Path:
    """Create a project folder holding its own SLO.md.

    Args:
        tmp_path (Path): The test's folder.

    Returns:
        Path: The project folder, used as the session's cwd.
    """
    project: Path = tmp_path / "project"
    write_instruction(folder=project, name="SLO.md", text=_PROJECT_TEXT)
    return project


def owned_entries(*, entries: list[ContextFileEntryDAO], roots: list[Path]) -> list[ContextFileEntryDAO]:
    """Keep the entries this test wrote, so files above the temp folder cannot change the assertions.

    Args:
        entries (list[ContextFileEntryDAO]): Everything discovery returned.
        roots (list[Path]): The folders the test owns.

    Returns:
        list[ContextFileEntryDAO]: The owned entries, in discovery order.
    """
    return [entry for entry in entries if any(Path(entry.path).is_relative_to(root) for root in roots)]


class TestGlobalFolder:
    """Where the node's global instructions live."""

    def test_global_folder_is_dot_slo_under_home(self) -> None:
        """The folder follows HOME, not SLO_HOME, like the saved settings file."""
        assert ProjectContextDiscovery.global_folder() == Path.home() / ".slo"


class TestAlwaysFollowInstructions:
    """``~/.slo/ALWAYS_FOLLOW.md`` is read into every prompt, after every project file."""

    def test_always_follow_file_is_the_last_entry(self, tmp_path: Path) -> None:
        """Global SLO.md first, then the project, then the always-follow prompts."""
        global_folder: Path = ProjectContextDiscovery.global_folder()
        write_instruction(folder=global_folder, name=GLOBAL_INSTRUCTIONS_FILE_NAME, text="Global rules.")
        write_instruction(folder=global_folder, name=ALWAYS_FOLLOW_FILE_NAME, text=_ALWAYS_FOLLOW_TEXT)
        project: Path = build_project(tmp_path=tmp_path)

        entries: list[ContextFileEntryDAO] = owned_entries(
            entries=ProjectContextDiscovery.invoke(cwd=str(project)), roots=[global_folder, project]
        )

        assert [(Path(entry.path).name, entry.tier) for entry in entries] == [
            ("SLO.md", "global"),
            ("SLO.md", "project"),
            ("ALWAYS_FOLLOW.md", "always_follow"),
        ]
        assert entries[-1].content == _ALWAYS_FOLLOW_TEXT

    def test_blank_always_follow_file_adds_nothing(self, tmp_path: Path) -> None:
        """An empty file the desktop created before the user typed is not an instruction."""
        global_folder: Path = ProjectContextDiscovery.global_folder()
        write_instruction(folder=global_folder, name=ALWAYS_FOLLOW_FILE_NAME, text=" \n\n")
        project: Path = build_project(tmp_path=tmp_path)

        entries: list[ContextFileEntryDAO] = ProjectContextDiscovery.invoke(cwd=str(project))

        assert all(entry.tier != "always_follow" for entry in entries)

    def test_prompt_ends_its_project_context_with_the_always_follow_prompts(self, tmp_path: Path) -> None:
        """The assembled system prompt holds the text, after the project's own SLO.md."""
        write_instruction(
            folder=ProjectContextDiscovery.global_folder(),
            name=ALWAYS_FOLLOW_FILE_NAME,
            text=_ALWAYS_FOLLOW_TEXT,
        )
        project: Path = build_project(tmp_path=tmp_path)

        prompt: str = SystemPromptBuilder.invoke(
            cwd=str(project), project_context_files=ProjectContextDiscovery.invoke(cwd=str(project))
        )

        assert f'path="{Path.home() / ".slo" / "ALWAYS_FOLLOW.md"}">\n{_ALWAYS_FOLLOW_TEXT}' in prompt
        assert (
            prompt.index(_PROJECT_TEXT)
            < prompt.index(_ALWAYS_FOLLOW_TEXT)
            < prompt.index("</project_context>")
        )


class TestBlankGlobalInstructions:
    """A blank global SLO.md counts as absent."""

    def test_blank_global_slo_md_does_not_shadow_agents_md(self, tmp_path: Path) -> None:
        """The desktop may create an empty SLO.md; the node's AGENTS.md is still read."""
        global_folder: Path = ProjectContextDiscovery.global_folder()
        write_instruction(folder=global_folder, name=GLOBAL_INSTRUCTIONS_FILE_NAME, text="")
        agents_file: Path = write_instruction(folder=global_folder, name="AGENTS.md", text="Agents rules.")

        entries: list[ContextFileEntryDAO] = ProjectContextDiscovery.invoke(cwd=str(tmp_path))

        global_entries: list[ContextFileEntryDAO] = [entry for entry in entries if entry.tier == "global"]
        assert [(entry.path, entry.content) for entry in global_entries] == [
            (str(agents_file), "Agents rules.")
        ]
