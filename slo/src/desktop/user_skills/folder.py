"""The user skills folder as the root of the skill editor's files (114.b.S §5.2)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from config.cfg import resolve_user_skills_dir
from src.desktop.protocol import DesktopRequestError

__all__ = ["UserSkillsFolder"]

_FOLDER_MODE: int = 0o755
_UNAVAILABLE_MESSAGE: str = "The user skills folder is not available."


class UserSkillsFolder:
    """Gives the user skills folder, creating it on first use.

    WHAT: Implements the ``WorkdirSource`` port of ``WorkspaceFileService``, so the skill editor's reads and
        writes are confined to this folder by the workspace's own rules, and gives ``UserSkillCatalog`` its root.
    WHO: Built once by ``slo desktop-helper``.
    WHEN: Resolved at every request (``SLO_USER_SKILLS_DIR``, else ``$SLO_HOME/user_skills``), so it follows the
        helper's environment.
    """

    async def workdir_of(self, *, session_id: str) -> Path:
        """Return the user skills folder; ``session_id`` is always the fixed access id and is not used.

        Args:
            session_id (str): ``USER_SKILLS_ACCESS_ID``.

        Returns:
            Path: The folder, which exists.

        Raises:
            DesktopRequestError: ``workspace_unavailable`` when it cannot be created.
        """
        return await asyncio.to_thread(self.get_or_create_path)

    def get_or_create_path(self) -> Path:
        """Return the folder, creating it (and its parents) when it is missing. Blocking.

        Returns:
            Path: The folder as configured (not resolved).

        Raises:
            DesktopRequestError: ``workspace_unavailable`` when it cannot be created.
        """
        folder: Path = resolve_user_skills_dir()
        try:
            folder.mkdir(mode=_FOLDER_MODE, parents=True, exist_ok=True)
        except OSError as error:
            raise DesktopRequestError(code="workspace_unavailable", message=_UNAVAILABLE_MESSAGE) from error
        return folder
