"""Real SQLite compatibility and atomicity checks for the folder registry schema."""

import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from src.desktop.project_folders.registry import ProjectFolderRegistry, ProjectFolderRegistryUnavailable


LEGACY_SCHEMA = """
CREATE TABLE project_folders (
    folder_id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
    project_home TEXT NOT NULL, requested_project_home TEXT NOT NULL,
    folder_path TEXT NOT NULL, destination_key TEXT NOT NULL, created_at TEXT NOT NULL,
    state TEXT NOT NULL, problem TEXT, branch TEXT, base_commit TEXT
);
CREATE UNIQUE INDEX project_folders_destination ON project_folders(destination_key) WHERE state <> 'failed';
CREATE INDEX project_folders_state ON project_folders(state);
CREATE INDEX legacy_name ON project_folders(name);
CREATE TABLE folder_registry_revision (epoch TEXT NOT NULL, counter INTEGER NOT NULL);
INSERT INTO folder_registry_revision VALUES ('epoch', 42);
PRAGMA user_version = 1;
"""


def legacy_database(*, home: Path, invalid: bool = False) -> tuple:
    """Create a pre-constraint registry with a positional twelve-column row."""
    home.mkdir()
    row = (str(uuid4()), 'workspace', 'notes', '/project', '/project', '/folder', '/folder',
           '2026-01-01T00:00:00Z', 'ready', None, 'bad' if invalid else None, None)
    with sqlite3.connect(home / 'project-folders.db') as connection:
        connection.executescript(LEGACY_SCHEMA)
        connection.execute('INSERT INTO project_folders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', row)
    return row


async def test_legacy_registry_preserves_positional_rows_indexes_revision_and_constraints(tmp_path: Path) -> None:
    """Opening an existing v1 installs constraints without changing its wire/storage shape."""
    home = tmp_path / 'desktop'
    row = legacy_database(home=home)
    registry = ProjectFolderRegistry(desktop_home=home)
    try:
        await registry.list_creating()
        competing = ProjectFolderRegistry(desktop_home=home)
        try:
            with pytest.raises(ProjectFolderRegistryUnavailable) as error:
                await competing.list_creating()
            assert error.value.reason == 'locked'
        finally:
            await competing.close()
        with sqlite3.connect(home / 'project-folders.db') as connection:
            assert connection.execute('SELECT * FROM project_folders').fetchone() == row
            assert len(connection.execute('PRAGMA table_info(project_folders)').fetchall()) == 12
            assert connection.execute('SELECT * FROM folder_registry_revision').fetchone() == ('epoch', 42)
            assert connection.execute('PRAGMA user_version').fetchone() == (1,)
            indexes = {r[1] for r in connection.execute('PRAGMA index_list(project_folders)')}
            assert {'legacy_name', 'project_folders_destination', 'project_folders_state'} <= indexes
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute("UPDATE project_folders SET branch='invalid'")
            connection.execute('INSERT INTO project_folders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                               (str(uuid4()), 'worktree', 'feature', '/project', '/project', '/other', '/other',
                                row[7], 'creating', None, 'slo/feature', None))
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute("UPDATE project_folders SET state='ready' WHERE kind='worktree'")
    finally:
        await registry.close()


async def test_invalid_legacy_registry_rolls_back_and_releases_lock(tmp_path: Path) -> None:
    """A rejected legacy row leaves schema, data, indexes and revision untouched."""
    home = tmp_path / 'desktop'
    row = legacy_database(home=home, invalid=True)
    path = home / 'project-folders.db'
    with sqlite3.connect(path) as connection:
        before = connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    registry = ProjectFolderRegistry(desktop_home=home)
    try:
        with pytest.raises(ProjectFolderRegistryUnavailable):
            await registry.list_creating()
        with sqlite3.connect(path) as connection:
            assert connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall() == before
            assert connection.execute('SELECT * FROM project_folders').fetchone() == row
            assert connection.execute('SELECT * FROM folder_registry_revision').fetchone() == ('epoch', 42)
            assert connection.execute('PRAGMA user_version').fetchone() == (1,)
            connection.execute('UPDATE project_folders SET branch=NULL')
        other = ProjectFolderRegistry(desktop_home=home)
        try:
            assert await other.list_creating() == []
        finally:
            await other.close()
    finally:
        await registry.close()


async def test_new_registry_enforces_same_constraints(tmp_path: Path) -> None:
    """A newly created v1 rejects the same invalid positional inserts."""
    home = tmp_path / 'desktop'
    registry = ProjectFolderRegistry(desktop_home=home)
    try:
        await registry.list_creating()
        with sqlite3.connect(home / 'project-folders.db') as connection:
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute('INSERT INTO project_folders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                                   (str(uuid4()), 'workspace', 'notes', '/p', '/p', '/f', '/f', 'now',
                                    'ready', None, 'bad', None))
    finally:
        await registry.close()
