"""The node's global instructions folder as the root of the SLO.md tabs' files (114.b.S2 §4.2)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from src.agents.slo_agent.project_context.service import (
    ALWAYS_FOLLOW_FILE_NAME,
    GLOBAL_INSTRUCTIONS_FILE_NAME,
    ProjectContextDiscovery,
)
from src.desktop.protocol import DesktopRequestError
from src.desktop.slo_instructions.dao import SloInstructionDocumentDAO, SloInstructionListDAO

__all__ = ["SloInstructionsFolder"]

_FOLDER_MODE: int = 0o700
"""``~/.slo`` also holds the saved settings and their secrets, so a folder created here is the owner's only."""
_UNAVAILABLE_MESSAGE: str = "The Slo instructions folder is not available."


class SloInstructionsFolder:
    """Gives the global instructions folder (``~/.slo``) and says which instruction files it holds.

    WHAT: Implements the ``WorkdirSource`` port of ``WorkspaceFileService``, so the tabs' reads and writes are
        confined by the workspace's own rules; the payload DAOs narrow every path to the two instruction files.
        Serves ``slo_instructions_list``.
    WHO: Built once by ``slo desktop-helper``.
    WHEN: Resolved at every request from ``ProjectContextDiscovery.global_folder()``, the folder Slo reads.
    """

    async def workdir_of(self, *, session_id: str) -> Path:
        """Return the global folder; ``session_id`` is always the fixed access id and is not used.

        Args:
            session_id (str): ``SLO_INSTRUCTIONS_ACCESS_ID``.

        Returns:
            Path: The folder, which exists.

        Raises:
            DesktopRequestError: ``workspace_unavailable`` when it cannot be created.
        """
        return await asyncio.to_thread(self._get_or_create_path)

    async def list_documents(self) -> SloInstructionListDAO:
        """Say where the folder is and whether each instruction file exists.

        Returns:
            SloInstructionListDAO: The global SLO.md, then the always-follow prompts.

        Raises:
            DesktopRequestError: ``workspace_unavailable`` when the folder cannot be created.
        """
        return await asyncio.to_thread(self._list_documents_sync)

    def _list_documents_sync(self) -> SloInstructionListDAO:
        """Stat both files. Runs in a worker thread.

        Returns:
            SloInstructionListDAO: The list.
        """
        folder: Path = self._get_or_create_path().resolve()
        return SloInstructionListDAO(
            folder=str(folder),
            documents=[
                SloInstructionDocumentDAO(
                    path=GLOBAL_INSTRUCTIONS_FILE_NAME,
                    role="global",
                    exists=(folder / GLOBAL_INSTRUCTIONS_FILE_NAME).is_file(),
                ),
                SloInstructionDocumentDAO(
                    path=ALWAYS_FOLLOW_FILE_NAME,
                    role="always_follow",
                    exists=(folder / ALWAYS_FOLLOW_FILE_NAME).is_file(),
                ),
            ],
        )

    @staticmethod
    def _get_or_create_path() -> Path:
        """Return the folder, creating it (and its parents) when it is missing. Blocking.

        Returns:
            Path: The folder as Slo resolves it (not resolved further).

        Raises:
            DesktopRequestError: ``workspace_unavailable`` when it cannot be created.
        """
        folder: Path = ProjectContextDiscovery.global_folder()
        try:
            folder.mkdir(mode=_FOLDER_MODE, parents=True, exist_ok=True)
        except OSError as error:
            raise DesktopRequestError(code="workspace_unavailable", message=_UNAVAILABLE_MESSAGE) from error
        return folder
