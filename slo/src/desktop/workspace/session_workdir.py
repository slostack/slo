"""Where a session's worktree comes from (114.a.4 §6.3.1).

The desktop never sends a folder: it names a session, and the helper reads that session's ``workdir``
from its own ``session.json``. So the renderer can never choose the confinement root.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import DesktopRequestError
from src.desktop.sessions.dao import is_canonical_session_id

__all__ = ["SessionWorkdirResolver", "WorkdirSource"]

_SESSION_NOT_FOUND_MESSAGE: str = "The session was not found."


class WorkdirSource(Protocol):
    """The root folder a ``WorkspaceFileService`` confines every path to (114.b.S).

    ``SessionWorkdirResolver`` gives a session's worktree; ``UserSkillsFolder`` gives the user skills folder,
    so the settings tab's skill editor reuses every workspace rule unchanged.
    """

    async def workdir_of(self, *, session_id: str) -> Path:
        """Return the root folder for the request's ``session_id``.

        Raises:
            DesktopRequestError: When there is no usable root.
        """
        ...


class SessionWorkdirResolver:
    """Reads a session's workdir from its own session.json; the only place the desktop learns a worktree.

    It reads the same store as the session finder but needs no liveness: a stopped session's files can
    still be browsed.
    """

    def __init__(self, *, history_store: FilesystemSessionHistoryStore) -> None:
        """Hold the store that owns every ``session.json``.

        Args:
            history_store (FilesystemSessionHistoryStore): The real history store.
        """
        self._history_store: FilesystemSessionHistoryStore = history_store

    async def workdir_of(self, *, session_id: str) -> Path:
        """Return the workdir recorded for one session.

        WHO: ``WorkspaceFileService`` calls it at the start of every workspace operation.

        Args:
            session_id (str): Session named by the request.

        Returns:
            Path: The recorded workdir. Confinement checks it exists.

        Raises:
            DesktopRequestError: ``session_not_found`` for a non-canonical id or a session without metadata;
                ``workspace_unavailable`` when the metadata cannot be read.
        """
        if not is_canonical_session_id(session_id=session_id):
            raise DesktopRequestError(code="session_not_found", message=_SESSION_NOT_FOUND_MESSAGE)
        try:
            metadata: SessionHistoryMetadataDAO = await self._history_store.read_metadata(
                session_id=session_id
            )
        except FileNotFoundError as error:
            raise DesktopRequestError(code="session_not_found", message=_SESSION_NOT_FOUND_MESSAGE) from error
        except (OSError, ValueError) as error:
            raise DesktopRequestError(
                code="workspace_unavailable", message="This session's folder is not available."
            ) from error
        return metadata.workdir
