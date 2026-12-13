"""SessionDeleter: the one entry point for deleting sessions from the desktop (sidebar-delete).

A session lives under ``<history root>/<session_id>/``: ``session.json``, ``events.jsonl``,
transcripts, compaction archives, lease files and the legacy ``children/`` capture directories.
FilesystemSessionHistoryStore owns that layout and removes one directory on request. This deleter
owns the policy around it: it resolves a session's descendant sub-agent sessions and refuses while
any of them is running, then asks the store to remove each one.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Optional

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import DesktopRequestError
from src.desktop.sessions.dao import LocalSessionSummaryDAO, SessionAvailability, is_canonical_session_id
from src.desktop.sessions.finder import LiveSessionFinder

__all__ = ["SessionDeleter"]


class SessionDeleter:
    """Deletes session histories, descendants first, through the live-session authority.

    WHAT: Resolves one session's descendant closure from the history metadata (stored parents and
        the legacy ``children/`` directories), refuses while the finder reports any member live or
        headless, and asks the history store to remove each member's directory.
    WHO: The helper router serves ``session_delete`` from here; ProjectFolderService asks it for
        the sessions of a folder being deleted. Only this deleter asks the store to remove sessions.
    WHEN: Once per delete request. Liveness is read first and nothing is cached, so a session
        that started since the last listing still refuses its own deletion.
    """

    def __init__(
        self,
        *,
        finder: LiveSessionFinder,
        history_store: FilesystemSessionHistoryStore,
    ) -> None:
        """Bind the deleter to the liveness authority and the history store it deletes from.

        Args:
            finder (LiveSessionFinder): The one owner of the live/headless/stopped rule.
            history_store (FilesystemSessionHistoryStore): Store whose root holds the sessions.
        """
        self._finder: LiveSessionFinder = finder
        self._history_store: FilesystemSessionHistoryStore = history_store

    async def delete_session(self, *, session_id: str) -> list[str]:
        """Delete one session and every descendant, after the running check.

        Args:
            session_id (str): Canonical UUID of the session to delete.

        Returns:
            list[str]: The deleted session ids, descendants first, the requested session last.

        Raises:
            DesktopRequestError: ``invalid_request`` when the id is not canonical,
                ``session_not_found`` when no readable session carries it, or
                ``session_is_running`` when the session or any descendant is live or headless.
        """
        if not is_canonical_session_id(session_id=session_id):
            raise DesktopRequestError(
                code="invalid_request", message="A session id must be a canonical UUID."
            )
        sessions: list[LocalSessionSummaryDAO] = await self._finder.list_sessions()
        descendants: list[str] = self.descendants_of(sessions=sessions, session_ids={session_id})
        return await self.delete_sessions(root_id=session_id, descendants=descendants, sessions=sessions)

    async def delete_sessions(
        self,
        *,
        root_id: str,
        descendants: list[str],
        sessions: list[LocalSessionSummaryDAO],
    ) -> list[str]:
        """Delete one root plus its already resolved descendants, after the running check.

        Args:
            root_id (str): Canonical UUID of the session the caller asked for.
            descendants (list[str]): Descendant session ids, resolved from one finder listing.
            sessions (list[LocalSessionSummaryDAO]): The same listing, the liveness authority.

        Returns:
            list[str]: The deleted session ids, descendants first, the root last.

        Raises:
            DesktopRequestError: ``session_not_found`` when the root is unknown,
                ``session_is_running`` when any member is live or headless.
        """
        summary_by_id: dict[str, LocalSessionSummaryDAO] = {
            summary.session_id: summary for summary in sessions
        }
        if root_id not in summary_by_id:
            raise DesktopRequestError(
                code="session_not_found", message="That session does not exist on this node."
            )
        self._ensure_none_running(summary_by_id=summary_by_id, session_ids=[*descendants, root_id])
        deleted: list[str] = []
        for member_id in [*descendants, root_id]:
            await self._remove_session_directory(session_id=member_id)
            deleted.append(member_id)
        return deleted

    @staticmethod
    def descendants_of(*, sessions: list[LocalSessionSummaryDAO], session_ids: set[str]) -> list[str]:
        """Return every descendant of the given ids, resolved from one listing.

        The same listing that decides liveness decides lineage, so a delete acts on one snapshot.
        The closure is cycle-safe: a child already claimed is never revisited.

        Args:
            sessions (list[LocalSessionSummaryDAO]): One finder listing.
            session_ids (set[str]): Root ids the closure starts from; not part of the result.

        Returns:
            list[str]: Descendant ids, parents before their own children.
        """
        children_by_parent: dict[str, list[str]] = {}
        for summary in sessions:
            if summary.parent_session_id is not None:
                children_by_parent.setdefault(summary.parent_session_id, []).append(summary.session_id)
        descendants: list[str] = []
        frontier: list[str] = sorted(session_ids)
        claimed: set[str] = set(session_ids)
        while frontier:
            parent_id: str = frontier.pop(0)
            for child_id in sorted(children_by_parent.get(parent_id, [])):
                if child_id in claimed:
                    continue
                claimed.add(child_id)
                descendants.append(child_id)
                frontier.append(child_id)
        return descendants

    async def list_sessions(self) -> list[LocalSessionSummaryDAO]:
        """Return one listing from the live-session authority this deleter shares.

        Returns:
            list[LocalSessionSummaryDAO]: Every listable local session with its state.
        """
        return await self._finder.list_sessions()

    async def sessions_in_folder(
        self,
        *,
        folder_path: Path,
        sessions: list[LocalSessionSummaryDAO],
    ) -> list[str]:
        """Return the listed sessions whose workdir is the folder or inside it.

        Workdirs are compared resolved, so a workdir written through a different spelling of the
        same directory still matches, and a path that only shares a prefix string never does.
        Resolution touches the filesystem, so it runs off the event loop. A session whose
        workdir is empty or cannot be resolved (a symlink loop, an unreadable parent) is
        not in the folder.

        Args:
            folder_path (Path): The folder's recorded path.
            sessions (list[LocalSessionSummaryDAO]): One finder listing.

        Returns:
            list[str]: Session ids whose workdir is the folder or below it.
        """
        return await asyncio.to_thread(
            self._sessions_in_folder_sync, folder_path=folder_path, sessions=sessions
        )

    @staticmethod
    def _sessions_in_folder_sync(*, folder_path: Path, sessions: list[LocalSessionSummaryDAO]) -> list[str]:
        """Resolve each workdir, skipping empty and unresolvable ones."""
        try:
            folder_resolved: str = str(folder_path.resolve())
        except (
            RuntimeError,
            OSError,
        ):  # a looped folder link: fall back to the recorded, safety-checked text
            folder_resolved = str(folder_path)
        matching: list[str] = []
        for summary in sessions:
            if not summary.project_path:
                continue
            try:
                workdir_resolved: str = str(Path(summary.project_path).resolve())
            except (RuntimeError, OSError):  # Python 3.11 reports a symlink loop as RuntimeError.
                continue
            if workdir_resolved == folder_resolved or workdir_resolved.startswith(folder_resolved + os.sep):
                matching.append(summary.session_id)
        return matching

    @staticmethod
    def running_session_ids(
        *,
        sessions: list[LocalSessionSummaryDAO],
        session_ids: list[str],
    ) -> list[str]:
        """Return the subset of the given ids the finder reports as live or headless.

        Args:
            sessions (list[LocalSessionSummaryDAO]): One finder listing, the liveness authority.
            session_ids (list[str]): Ids to filter.

        Returns:
            list[str]: The running ids, in the order they were given.
        """
        availability_by_id: dict[str, SessionAvailability] = {
            summary.session_id: summary.availability for summary in sessions
        }
        return [
            session_id
            for session_id in session_ids
            if availability_by_id.get(session_id) in ("live", "headless")
        ]

    @staticmethod
    def _ensure_none_running(
        *, summary_by_id: dict[str, LocalSessionSummaryDAO], session_ids: list[str]
    ) -> None:
        """Refuse the deletion when any member is live or headless.

        Args:
            summary_by_id (dict[str, LocalSessionSummaryDAO]): Listing indexed by session id.
            session_ids (list[str]): Members of the deletion closure.

        Raises:
            DesktopRequestError: ``session_is_running`` naming the first running member.
        """
        for member_id in session_ids:
            summary: Optional[LocalSessionSummaryDAO] = summary_by_id.get(member_id)
            if summary is not None and summary.availability in ("live", "headless"):
                raise DesktopRequestError(
                    code="session_is_running",
                    message="That session is running. Stop it first.",
                )

    async def _remove_session_directory(self, *, session_id: str) -> None:
        """Ask the history store, the owner of the session layout, to remove one session.

        A symlink planted at the session's path is never traversed nor unlinked: the store
        refuses it, the delete fails safe and the link stays.

        Args:
            session_id (str): Canonical session id.

        Raises:
            DesktopRequestError: ``session_not_found`` when the store refuses the path.
        """
        try:
            await self._history_store.delete_session(session_id=session_id)
        except (OSError, ValueError) as error:
            raise DesktopRequestError(
                code="session_not_found", message="That session cannot be deleted safely."
            ) from error
