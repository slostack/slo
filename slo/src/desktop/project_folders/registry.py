"""SQLite-backed folder reservations, serialized across the helper's tasks."""

import asyncio
import os
import sqlite3
from pathlib import Path
from typing import Callable, TypeVar, Literal
from uuid import UUID, uuid4

from src.desktop.instance_lock import (
    DesktopHelperInstanceLock,
    DesktopHelperAlreadyRunningError,
    DesktopHelperLockUnavailableError,
)
from src.desktop.project_folders.model import ProjectFolder

T = TypeVar("T")

_FOLDER_TABLE = """CREATE TABLE project_folders (
    folder_id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
    project_home TEXT NOT NULL, requested_project_home TEXT NOT NULL,
    folder_path TEXT NOT NULL, destination_key TEXT NOT NULL, created_at TEXT NOT NULL,
    state TEXT NOT NULL, problem TEXT, branch TEXT, base_commit TEXT,
    CONSTRAINT project_folder_contract CHECK (
        kind IN ('workspace', 'worktree') AND
        state IN ('creating', 'ready', 'needs_attention', 'failed') AND
        ((state IN ('failed', 'needs_attention') AND problem IS NOT NULL) OR
         (state IN ('creating', 'ready') AND problem IS NULL)) AND
        ((kind = 'workspace' AND branch IS NULL AND base_commit IS NULL) OR
         (kind = 'worktree' AND branch IS NOT NULL AND
          ((state = 'ready' AND base_commit IS NOT NULL) OR
           (state <> 'ready' AND base_commit IS NULL))))
    )
)"""


class ProjectFolderRegistryUnavailable(Exception):
    """A registry cannot be opened or used safely."""

    def __init__(self, *, reason: Literal["locked", "unavailable"]) -> None:
        """Retain the stable failure category without exposing filesystem details."""
        self.reason = reason
        super().__init__(reason)


class ProjectFolderSnapshotChanged(Exception):
    """A continuation no longer belongs to the current snapshot."""


class ProjectFolderRegistry:
    """Own the registry connection, its file lock and transaction boundaries."""

    def __init__(self, *, desktop_home: Path) -> None:
        """Create a lazy registry without touching the filesystem."""
        self._home = desktop_home
        self.registry_connection_lock = asyncio.Lock()
        self._connection: sqlite3.Connection | None = None
        self._lock: DesktopHelperInstanceLock | None = None
        self._closed = False

    def _open(self) -> sqlite3.Connection:
        """Open and migrate the registry while holding the connection lock."""
        if self._closed:
            raise RuntimeError("registry closed")
        if self._connection is not None:
            return self._connection
        self._home.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = DesktopHelperInstanceLock.acquire(lock_path=self._home / "project-folders.lock")
        connection: sqlite3.Connection | None = None
        try:
            path = self._home / "project-folders.db"
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            connection.row_factory = sqlite3.Row
            if connection.execute("PRAGMA user_version").fetchone()[0] > 1:
                raise ProjectFolderRegistryUnavailable(reason="unavailable")
            self._migrate(connection=connection)
        except BaseException:
            try:
                if connection is not None:
                    connection.close()
            finally:
                lock.release()
            raise
        self._lock, self._connection = lock, connection
        return connection

    @staticmethod
    def _migrate(*, connection: sqlite3.Connection) -> None:
        """Install the v1 contract atomically without changing its twelve-column layout."""
        connection.execute("BEGIN IMMEDIATE")
        try:
            table = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='project_folders'"
            ).fetchone()
            if table is None:
                connection.execute(_FOLDER_TABLE)
            elif "project_folder_contract" not in table[0]:
                indexes = connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='project_folders' AND sql IS NOT NULL"
                ).fetchall()
                connection.execute("ALTER TABLE project_folders RENAME TO project_folders_legacy")
                connection.execute(_FOLDER_TABLE)
                connection.execute("INSERT INTO project_folders SELECT * FROM project_folders_legacy")
                connection.execute("DROP TABLE project_folders_legacy")
                for index in indexes:
                    connection.execute(index[0])
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS project_folders_destination ON project_folders(destination_key) WHERE state <> 'failed'"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS project_folders_state ON project_folders(state)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS folder_registry_revision (epoch TEXT NOT NULL, counter INTEGER NOT NULL)"
            )
            if connection.execute("SELECT count(*) FROM folder_registry_revision").fetchone()[0] == 0:
                connection.execute("INSERT INTO folder_registry_revision VALUES (?, 0)", (str(uuid4()),))
            connection.execute("PRAGMA user_version = 1")
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise

    async def _run(self, *, action: Callable[[sqlite3.Connection], T], write: bool = False) -> T:
        """Run one transaction in a worker, with no concurrent connection use."""

        def transact() -> T:
            connection = self._open()
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                result = action(connection)
                connection.execute("COMMIT")
                return result
            except BaseException:
                connection.execute("ROLLBACK")
                raise

        async with self.registry_connection_lock:
            try:
                return await self._drain_thread(action=transact)
            except DesktopHelperAlreadyRunningError as error:
                raise ProjectFolderRegistryUnavailable(reason="locked") from error
            except (DesktopHelperLockUnavailableError, OSError, sqlite3.Error) as error:
                raise ProjectFolderRegistryUnavailable(reason="unavailable") from error

    @staticmethod
    async def _drain_thread(*, action: Callable[[], T]) -> T:
        """Keep the connection lock until the thread ends, even under repeated cancellation."""
        task = asyncio.create_task(asyncio.to_thread(action))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        if cancelled:
            if not task.cancelled():
                task.exception()
            raise asyncio.CancelledError
        return task.result()

    async def find(self, *, folder_id: UUID) -> ProjectFolder | None:
        """Read one reservation by its stable request identity.

        Args:
            folder_id (UUID): The reservation id.

        Returns:
            ProjectFolder | None: The record, or None when unknown.
        """

        def query(connection: sqlite3.Connection) -> ProjectFolder | None:
            row = connection.execute(
                "SELECT * FROM project_folders WHERE folder_id = ?", (str(folder_id),)
            ).fetchone()
            return ProjectFolder.model_validate(dict(row)) if row else None

        return await self._run(action=query)

    async def list_creating(self) -> list[ProjectFolder]:
        """Read unfinished reservations for startup recovery.

        Returns:
            list[ProjectFolder]: Every reservation still in state ``creating``.
        """

        def query(connection: sqlite3.Connection) -> list[ProjectFolder]:
            rows = connection.execute(
                "SELECT * FROM project_folders WHERE state='creating' ORDER BY folder_id"
            ).fetchall()
            return [ProjectFolder.model_validate(dict(row)) for row in rows]

        return await self._run(action=query)

    async def reserve(self, *, folder: ProjectFolder) -> tuple[str, ProjectFolder | None]:
        """Commit a new reservation and advance its snapshot revision.

        Args:
            folder (ProjectFolder): The reservation to record.

        Returns:
            tuple[str, ProjectFolder | None]: ``reserved`` or ``replayed`` with the record, or
                ``request_conflict`` / ``destination_taken`` with None.
        """

        def insert(connection: sqlite3.Connection) -> tuple[str, ProjectFolder | None]:
            row = connection.execute(
                "SELECT * FROM project_folders WHERE folder_id = ?", (str(folder.folder_id),)
            ).fetchone()
            if row:
                existing = ProjectFolder.model_validate(dict(row))
                if (existing.kind, existing.requested_project_home, existing.name) == (
                    folder.kind,
                    folder.requested_project_home,
                    folder.name,
                ):
                    return "replayed", existing
                return "request_conflict", None
            if connection.execute(
                "SELECT 1 FROM project_folders WHERE destination_key = ? AND state <> 'failed'",
                (folder.destination_key,),
            ).fetchone():
                return "destination_taken", None
            data = folder.model_dump(mode="json")
            connection.execute(
                "INSERT INTO project_folders VALUES (:folder_id,:kind,:name,:project_home,:requested_project_home,:folder_path,:destination_key,:created_at,:state,:problem,:branch,:base_commit)",
                data,
            )
            connection.execute("UPDATE folder_registry_revision SET counter = counter + 1")
            return "reserved", folder

        return await self._run(action=insert, write=True)

    async def finish(
        self, *, folder_id: UUID, state: str, problem: str | None = None, base_commit: str | None = None
    ) -> None:
        """Transition a creating reservation once and advance the revision.

        Args:
            folder_id (UUID): The reservation to finish.
            state (str): The terminal state.
            problem (str | None): Why it failed or needs attention.
            base_commit (str | None): Commit a worktree was created from.

        Raises:
            RuntimeError: The folder is not in the ``creating`` state (the transaction rolls back).
            ProjectFolderRegistryUnavailable: The registry is locked or its database failed.
        """

        def update(connection: sqlite3.Connection) -> None:
            result = connection.execute(
                "UPDATE project_folders SET state=?, problem=?, base_commit=? WHERE folder_id=? AND state='creating'",
                (state, problem, base_commit, str(folder_id)),
            )
            if result.rowcount != 1:
                raise RuntimeError("folder is not creating")
            connection.execute("UPDATE folder_registry_revision SET counter = counter + 1")

        await self._run(action=update, write=True)

    async def list_page(
        self, *, after_folder_id: UUID | None, revision: str | None = None
    ) -> tuple[str, list[ProjectFolder], UUID | None]:
        """Read up to fifty nonfailed reservations and a snapshot revision.

        Args:
            after_folder_id (UUID | None): Cursor; read folders after this id.
            revision (str | None): Revision the cursor was issued under.

        Returns:
            tuple[str, list[ProjectFolder], UUID | None]: The revision, the page and the next cursor.

        Raises:
            ProjectFolderSnapshotChanged: The revision no longer matches the registry.
        """

        def query(connection: sqlite3.Connection) -> tuple[str, list[ProjectFolder], UUID | None]:
            epoch, counter = connection.execute(
                "SELECT epoch,counter FROM folder_registry_revision"
            ).fetchone()
            current_revision = f"{epoch}:{counter}"
            if revision is not None and revision != current_revision:
                raise ProjectFolderSnapshotChanged()
            rows = connection.execute(
                "SELECT * FROM project_folders WHERE state <> 'failed' AND folder_id > ? ORDER BY folder_id LIMIT 51",
                (str(after_folder_id) if after_folder_id else "",),
            ).fetchall()
            folders = [ProjectFolder.model_validate(dict(row)) for row in rows[:50]]
            return current_revision, folders, folders[-1].folder_id if len(rows) > 50 else None

        return await self._run(action=query)

    async def remove(self, *, folder_id: UUID) -> bool:
        """Delete one reservation row and advance the snapshot revision.

        Args:
            folder_id (UUID): Reservation to remove.

        Returns:
            bool: True when a row was deleted; False when the id was unknown, which is
                not an error because the caller checks first.
        """

        def delete(connection: sqlite3.Connection) -> bool:
            result = connection.execute("DELETE FROM project_folders WHERE folder_id = ?", (str(folder_id),))
            if result.rowcount:
                connection.execute("UPDATE folder_registry_revision SET counter = counter + 1")
            return result.rowcount == 1

        return await self._run(action=delete, write=True)

    async def close(self) -> None:
        """Close the connection before releasing the process-wide lock."""

        def close_sync() -> None:
            self._closed = True
            if self._connection is not None:
                self._connection.close()
            if self._lock is not None:
                self._lock.release()

        async with self.registry_connection_lock:
            await self._drain_thread(action=close_sync)
