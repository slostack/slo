"""Lists and creates the node's user skills for the settings tab (114.b.S §5.2).

A skill is a ``SKILL.md`` in a folder under the user skills folder, as ``SkillsLoader`` reads it. Its front
matter is parsed by ``SkillsLoader.extract_frontmatter``, so the list names a skill the way Slo loads it.
Paths, names and content are never logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from pathlib import Path
from typing import Optional

import yaml

from config.logger import log_info
from src.agents.slo_agent.skills.service import SkillsLoader
from src.desktop.protocol import DesktopRequestError
from src.desktop.user_skills.dao import (
    UserSkillCreatedDAO,
    UserSkillCreatePayloadDAO,
    UserSkillListDAO,
    UserSkillSummaryDAO,
)
from src.desktop.user_skills.folder import UserSkillsFolder
from src.desktop.workspace.atomic_write import write_text_atomically
from src.desktop.workspace.dao import FileVersionDAO
from src.desktop.workspace.limits import WALK_DEADLINE_SECONDS
from src.utils.worktree_path import ConfinedPathDAO, WorktreeConfinement

__all__ = ["USER_SKILLS_LIST_MAX", "UserSkillCatalog"]

USER_SKILLS_LIST_MAX: int = 500
_SKILL_FILE_NAME: str = "SKILL.md"
_FRONT_MATTER_READ_BYTES: int = 65_536
"""Front matter sits at the top; reading more would only slow a long list."""


class UserSkillCatalog:
    """The user skills of one node: which exist, and a new one from the template.

    WHAT: Serves ``user_skills_list`` and ``user_skill_create``. Reading and saving a skill's text is the skill
        editor's ``WorkspaceFileService`` over the same folder.
    WHO: ``DesktopHelper._dispatch``.
    WHEN: For as long as the helper runs; nothing is cached, so a skill the agent writes shows on the next list.
    """

    def __init__(self, *, folder: UserSkillsFolder) -> None:
        """Hold the folder.

        Args:
            folder (UserSkillsFolder): The user skills folder.
        """
        self._folder: UserSkillsFolder = folder

    async def list_skills(self) -> UserSkillListDAO:
        """List every skill folder holding a SKILL.md, sorted by slug. Hidden folders are skipped.

        Returns:
            UserSkillListDAO: At most ``USER_SKILLS_LIST_MAX`` skills; ``truncated`` when the limit or the walk
                deadline stopped the scan.

        Raises:
            DesktopRequestError: ``workspace_unavailable`` when the folder cannot be created.
        """
        return await asyncio.to_thread(self._list_skills_sync)

    async def create_skill(self, *, payload: UserSkillCreatePayloadDAO) -> UserSkillCreatedDAO:
        """Create ``<slug>/SKILL.md`` from the template. Never replaces an existing skill.

        Args:
            payload (UserSkillCreatePayloadDAO): Slug and one-line description.

        Returns:
            UserSkillCreatedDAO: The new file's path and version.

        Raises:
            DesktopRequestError: ``user_skill_exists`` when the slug has a SKILL.md; ``path_outside_worktree`` when
                the slug's folder is a link out of the folder; ``workspace_unavailable`` when the folder is missing.
        """
        created: UserSkillCreatedDAO = await asyncio.to_thread(self._create_skill_sync, payload=payload)
        log_info(msg="desktop_user_skill_created")
        return created

    def _list_skills_sync(self) -> UserSkillListDAO:
        """Walk the folder for skill files. Runs in a worker thread.

        Returns:
            UserSkillListDAO: The sorted skills.
        """
        root: Path = self._folder.get_or_create_path().resolve()
        deadline: float = time.monotonic() + WALK_DEADLINE_SECONDS
        skill_files: list[Path] = []
        is_truncated: bool = False
        for folder, folder_names, file_names in os.walk(root, followlinks=False):
            folder_names[:] = sorted(name for name in folder_names if not name.startswith("."))
            if Path(folder) != root and _SKILL_FILE_NAME in file_names:
                skill_files.append(Path(folder) / _SKILL_FILE_NAME)
            if len(skill_files) >= USER_SKILLS_LIST_MAX or time.monotonic() > deadline:
                is_truncated = True
                break
        skills: list[UserSkillSummaryDAO] = [_summary_of(root=root, skill_file=path) for path in skill_files]
        return UserSkillListDAO(
            folder=str(root), skills=sorted(skills, key=lambda skill: skill.slug), truncated=is_truncated
        )

    def _create_skill_sync(self, *, payload: UserSkillCreatePayloadDAO) -> UserSkillCreatedDAO:
        """Write the template into a new skill folder. Runs in a worker thread.

        Args:
            payload (UserSkillCreatePayloadDAO): Slug and description.

        Returns:
            UserSkillCreatedDAO: The new file's path and version.
        """
        confinement: WorktreeConfinement = WorktreeConfinement(root=self._folder.get_or_create_path())
        skill_folder: ConfinedPathDAO = confinement.resolve_inside(raw_path=payload.slug, must_exist=False)
        skill_folder.absolute.mkdir(exist_ok=True)
        skill_file: ConfinedPathDAO = confinement.resolve_inside(
            raw_path=f"{payload.slug}/{_SKILL_FILE_NAME}", must_exist=False
        )
        _ensure_skill_absent(skill_file=skill_file.absolute, slug=payload.slug)
        content: bytes = _template_of(payload=payload).encode("utf-8")
        write_text_atomically(
            target=skill_file.absolute,
            data=content,
            mode=None,
            before_replace=lambda: _ensure_skill_absent(skill_file=skill_file.absolute, slug=payload.slug),
        )
        status: os.stat_result = skill_file.absolute.stat()
        return UserSkillCreatedDAO(
            path=skill_file.relative,
            version=FileVersionDAO(
                mtime_ns=status.st_mtime_ns, size_bytes=status.st_size, sha256=hashlib.sha256(content).hexdigest()
            ),
        )


def _summary_of(*, root: Path, skill_file: Path) -> UserSkillSummaryDAO:
    """Name one skill from its front matter, falling back to its folder.

    Args:
        root (Path): The resolved user skills folder.
        skill_file (Path): A SKILL.md under it.

    Returns:
        UserSkillSummaryDAO: The list entry.
    """
    slug: str = skill_file.parent.relative_to(root).as_posix()
    front_matter: dict[str, object] = _front_matter_of(skill_file=skill_file)
    name: Optional[object] = front_matter.get("name")
    description: Optional[object] = front_matter.get("description")
    return UserSkillSummaryDAO(
        slug=slug,
        path=f"{slug}/{_SKILL_FILE_NAME}",
        name=str(name) if name else slug,
        description=str(description).strip() if description else "",
    )


def _front_matter_of(*, skill_file: Path) -> dict[str, object]:
    """Return the skill's front matter, or an empty mapping when it has none or it does not parse.

    Args:
        skill_file (Path): A SKILL.md.

    Returns:
        dict[str, object]: The parsed front matter.
    """
    try:
        with skill_file.open("rb") as handle:
            head: str = handle.read(_FRONT_MATTER_READ_BYTES).decode("utf-8", errors="replace")
        return SkillsLoader.extract_frontmatter(raw=head)
    except (OSError, yaml.YAMLError):
        return {}


def _ensure_skill_absent(*, skill_file: Path, slug: str) -> None:
    """Raise when the skill's SKILL.md exists already.

    Args:
        skill_file (Path): The skill file to create.
        slug (str): The slug, for the message (the user typed it).

    Raises:
        DesktopRequestError: ``user_skill_exists``.
    """
    if skill_file.exists():
        raise DesktopRequestError(code="user_skill_exists", message=f"A skill named {slug} already exists.")


def _template_of(*, payload: UserSkillCreatePayloadDAO) -> str:
    """Return a new SKILL.md in the layout the ``create-user-skill`` skill prescribes.

    The front matter is written by ``yaml.safe_dump``, so a description with ``:`` or ``#`` stays one value.

    Args:
        payload (UserSkillCreatePayloadDAO): Slug and description.

    Returns:
        str: The whole file.
    """
    when_to_use: str = "Use when <describe the requests this skill is for>."
    front_matter: str = yaml.safe_dump(
        {
            "name": payload.slug,
            "description": payload.description,
            "when_to_use": when_to_use,
            "group": "user",
            "kind": "skill",
        },
        sort_keys=False,
        allow_unicode=True,
        width=10_000,
    )
    title: str = " ".join(word.capitalize() for word in payload.slug.split("-"))
    return (
        f"---\n{front_matter}---\n\n# {title}\n\n## Skill summary\n\n"
        f"- **Name:** `{payload.slug}`\n- **Description:** {payload.description}\n"
        f"- **When to use:** {when_to_use}\n- **Group:** `user`\n- **Kind:** `skill`\n\n"
        "## Examples\n\n- <A request that should use this skill>\n\n"
        "## Guidance\n\n<The steps and rules Slo must follow when it uses this skill.>\n"
    )
