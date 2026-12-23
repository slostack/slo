"""Exercise entry commits and recovery against real workspace folders."""

from __future__ import annotations

import errno
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop import protocol
from src.desktop.protocol import DesktopRequestError
from src.desktop.workspace.no_replace_rename import NoReplaceRenamer
from src.desktop.workspace.service import WorkspaceFileService
from src.desktop.workspace.session_workdir import SessionWorkdirResolver
from src.utils.directory_handle import DirectoryHandle
from src.utils.worktree_path import WorktreeConfinement
from tests.desktop.workspace.test_workspace_file_service import WorkspaceUnderTest, build_workspace

if TYPE_CHECKING:
    from src.desktop.workspace.no_replace_rename import RenameCall
    from src.desktop.workspace.tombstones import TombstoneSweeper
    from src.desktop.workspace.trash import NodeTrash


class RenameFaults:
    """Act on real disk before a selected call or return a chosen errno."""

    def __init__(
        self, *, failures: dict[int, int] | None = None, actions: dict[int, Callable[[], None]] | None = None
    ) -> None:
        """Delegate other calls to the actual platform primitive."""
        from src.desktop.workspace.no_replace_rename import _libc_call_for

        real_call = _libc_call_for(platform=sys.platform)
        assert real_call is not None
        self.real_call: RenameCall = real_call
        self.failures = failures or {}
        self.actions = actions or {}
        self.calls = 0

    def __call__(self, *, source_fd: int, source_name: bytes, target_fd: int, target_name: bytes) -> int:
        """Attempt one rename, introducing the selected deterministic fault first."""
        self.calls += 1
        if self.calls in self.actions:
            self.actions[self.calls]()
        if self.calls in self.failures:
            return self.failures[self.calls]
        return self.real_call(
            source_fd=source_fd, source_name=source_name, target_fd=target_fd, target_name=target_name
        )


@pytest.fixture
async def entries(
    *, session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
) -> WorkspaceUnderTest:
    """A registered worktree with real session metadata."""
    return await build_workspace(history_store=session_history_store, root=tmp_path.resolve() / "worktree")


def entry_service(
    *,
    store: FilesystemSessionHistoryStore,
    renamer: NoReplaceRenamer | None = None,
    trash: NodeTrash | None = None,
    tombstones: TombstoneSweeper | None = None,
) -> WorkspaceFileService:
    """Use real workdir resolution and only the requested operation seams."""
    return WorkspaceFileService(
        workdirs=SessionWorkdirResolver(history_store=store),
        renamer=renamer,
        trash=trash,
        tombstones=tombstones,
    )


@pytest.mark.parametrize("failure,code", [(None, "file_exists"), (errno.ENOSYS, "rename_unsupported")])
async def test_1_a16_1_a17_rename_never_replaces_a_destination_created_at_commit(
    *,
    entries: WorkspaceUnderTest,
    session_history_store: FilesystemSessionHistoryStore,
    failure: int | None,
    code: str,
) -> None:
    """A destination raced into place is never replaced, even without kernel support."""
    source = entries.write(relative="a.md", content=b"mine")

    def race() -> None:
        """Occupy the target after the parent's handle has been acquired."""
        entries.write(relative="b.md", content=b"racer")

    call = RenameFaults(actions={1: race}, failures={} if failure is None else {1: failure})
    service = entry_service(store=session_history_store, renamer=NoReplaceRenamer(call=call))
    with pytest.raises(DesktopRequestError) as refused:
        await service.rename_entry(
            payload=protocol.WorkspaceRenamePayloadDAO(
                session_id=entries.session_id, path="a.md", new_path="b.md"
            )
        )
    assert refused.value.error.code == code
    assert source.read_bytes() == b"mine"
    assert (entries.root / "b.md").read_bytes() == b"racer"


def test_1_a22_a_swapped_folder_never_redirects_a_change(tmp_path: Path) -> None:
    """All pre-bound mutations stay on the held parent; a fresh walk refuses the swap."""
    assert hasattr(WorktreeConfinement, "bind_entry")
    from src.desktop.workspace.tombstones import TombstoneSweeper

    root = tmp_path.resolve() / "worktree"
    folder = root / "docs"
    folder.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    for where in (folder, outside):
        (where / "a.md").write_bytes(b"entry")
        (where / "remove.md").write_bytes(b"keep if outside")
    confinement = WorktreeConfinement(root=root)
    renamer = NoReplaceRenamer()
    with (
        confinement.bind_entry(raw_path="docs/a.md", must_exist=True) as source,
        confinement.bind_entry(raw_path="docs/b.md", must_exist=False) as target,
        confinement.bind_entry(raw_path="docs/new", must_exist=False) as new,
        confinement.bind_entry(raw_path="docs/remove.md", must_exist=True) as remove,
    ):
        moved = root / "moved"
        folder.rename(moved)
        folder.symlink_to(outside)
        assert source.rename_to(target=target, renamer=renamer).outcome == "renamed"
        new.create_folder()
        remove.remove_permanently(renamer=renamer, sweeper=TombstoneSweeper())
    assert sorted(item.name for item in outside.iterdir()) == ["a.md", "remove.md"]
    assert sorted(item.name for item in moved.iterdir()) == ["b.md", "new"]
    with pytest.raises(DesktopRequestError) as refused:
        confinement.bind_entry(raw_path="docs/a.md", must_exist=True)
    assert refused.value.error.code == "path_outside_worktree"
    folder.unlink()
    with pytest.raises(DesktopRequestError) as missing:
        confinement.bind_entry(raw_path="docs/a.md", must_exist=True)
    assert missing.value.error.code == "file_not_found"


@pytest.mark.parametrize("failure", [errno.EEXIST, errno.EIO])
def test_1_a25_case_only_rename_restores_and_reports_the_original_error(tmp_path: Path, failure: int) -> None:
    """A successful restore re-raises the original errno, not a halfway outcome."""
    assert hasattr(WorktreeConfinement, "bind_entry")

    source = tmp_path / "Readme.md"
    source.write_bytes(b"mine")
    with WorktreeConfinement(root=tmp_path).bind_entry(raw_path=source.name, must_exist=True) as entry:
        with pytest.raises(OSError) as refused:
            entry.rename_case_only(
                new_name="README.md", renamer=NoReplaceRenamer(call=RenameFaults(failures={2: failure}))
            )
    assert refused.value.errno == failure
    assert source.read_bytes() == b"mine"
    assert sorted(item.name for item in tmp_path.iterdir()) == ["Readme.md"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires a case-insensitive macOS volume")
@pytest.mark.ci_excluded(reason="needs a host CI does not have")
async def test_1_a26_case_insensitive_collision_stops_halfway(
    *, entries: WorkspaceUnderTest, session_history_store: FilesystemSessionHistoryStore
) -> None:
    """A real destination collision also blocks restoration of its case alias."""
    entries.write(relative="Readme.md", content=b"mine")
    if not (entries.root / "README.md").exists():
        pytest.skip("The macOS test volume is case-sensitive")

    def race() -> None:
        """Occupy both spellings on a case-insensitive volume after the first move."""
        entries.write(relative="README.md", content=b"racer")

    service = entry_service(
        store=session_history_store, renamer=NoReplaceRenamer(call=RenameFaults(actions={2: race}))
    )
    result = await service.rename_entry(
        payload=protocol.WorkspaceRenamePayloadDAO(
            session_id=entries.session_id, path="Readme.md", new_path="README.md"
        )
    )
    assert result.outcome == "stopped_halfway"
    assert result.recovery_path and result.recovery_path.startswith(".slo-rename-")
    assert (entries.root / result.recovery_path).read_bytes() == b"mine"
    assert (entries.root / "README.md").read_bytes() == b"racer"


def test_1_a40_case_only_rename_whose_restore_fails_stops_halfway(tmp_path: Path) -> None:
    """When neither subsequent move succeeds, the original bytes have a recovery name."""
    assert hasattr(WorktreeConfinement, "bind_entry")

    source = tmp_path / "Readme.md"
    source.write_bytes(b"mine")
    with WorktreeConfinement(root=tmp_path).bind_entry(raw_path=source.name, must_exist=True) as entry:
        result = entry.rename_case_only(
            new_name="README.md",
            renamer=NoReplaceRenamer(call=RenameFaults(failures={2: errno.EIO, 3: errno.EIO})),
        )
    assert result.outcome == "stopped_halfway"
    assert result.recovery_name and result.recovery_name.startswith(".slo-rename-")
    assert (tmp_path / result.recovery_name).read_bytes() == b"mine"
    assert not source.exists()


async def test_1_a40_failures_after_a_commit_point_are_never_refusals(
    *, entries: WorkspaceUnderTest, session_history_store: FilesystemSessionHistoryStore
) -> None:
    """A failed sweep startup leaves a hidden tombstone but returns a committed deletion."""
    assert hasattr(WorkspaceFileService, "delete_entry")
    from src.desktop.workspace.tombstones import TombstoneSweeper

    entries.write(relative="build/out", content=b"cache")
    entries.write(relative="keep.md", content=b"keep")

    def fail_to_start(*, sweep: Callable[[], None]) -> None:
        """Refuse startup before taking ownership of the work."""
        raise RuntimeError("thread unavailable")

    service = entry_service(store=session_history_store, tombstones=TombstoneSweeper(start=fail_to_start))
    result = await service.delete_entry(
        payload=protocol.WorkspaceDeletePayloadDAO(
            session_id=entries.session_id, path="build", disposal="permanent"
        )
    )
    assert result.path == "build" and result.disposal == "permanent"
    assert not (entries.root / "build").exists()
    (tombstone,) = entries.root.glob(".slo-delete-*")
    assert (tombstone / "out").read_bytes() == b"cache"
    listed = await service.list_directory(
        payload=protocol.WorkspaceListPayloadDAO(session_id=entries.session_id, directory="")
    )
    indexed = await service.list_files(
        payload=protocol.WorkspaceListFilesPayloadDAO(session_id=entries.session_id)
    )
    assert [entry.name for entry in listed.entries] == indexed.paths == ["keep.md"]


@pytest.mark.parametrize(
    "scenario",
    [
        "swapped",
        pytest.param(
            "denied",
            marks=[
                pytest.mark.skipif(os.geteuid() == 0, reason="Root bypasses directory permissions"),
                pytest.mark.ci_excluded(reason="needs a host CI does not have"),
            ],
        ),
        pytest.param(
            "exdev",
            marks=pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Trash metadata"),
        ),
    ],
)
async def test_1_a34_trash_moves_only_the_bound_entry_and_cleans_up(
    *,
    entries: WorkspaceUnderTest,
    session_history_store: FilesystemSessionHistoryStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """Trash uses the pinned source and removes its own metadata on a failed move."""
    assert hasattr(WorkspaceFileService, "delete_entry")
    from src.desktop.workspace.trash import NodeTrash

    monkeypatch.setenv(name="XDG_DATA_HOME", value=str(tmp_path))
    trash_root = tmp_path / (".Trash" if sys.platform == "darwin" else "Trash")
    trash_root.mkdir()
    files = trash_root if sys.platform == "darwin" else trash_root / "files"
    if files != trash_root:
        files.mkdir()
    source = entries.write(relative="docs/a.txt", content=b"mine")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / source.name).write_bytes(b"outside")
    moved = entries.root / "moved"

    def swap() -> None:
        """Replace the spelling of the source parent while the directory is held."""
        source.parent.rename(moved)
        source.parent.symlink_to(outside)

    call = RenameFaults(
        actions={1: swap} if scenario == "swapped" else {},
        failures={1: errno.EXDEV} if scenario == "exdev" else {},
    )
    service = entry_service(
        store=session_history_store, trash=NodeTrash(home=tmp_path, renamer=NoReplaceRenamer(call=call))
    )
    request = protocol.WorkspaceDeletePayloadDAO(
        session_id=entries.session_id, path="docs/a.txt", disposal="trash"
    )
    if scenario == "swapped":
        result = await service.delete_entry(payload=request)
        assert result.disposal == "trash"
        assert (files / source.name).read_bytes() == b"mine"
        assert not (moved / source.name).exists()
        assert source.read_bytes() == b"outside"
    else:
        if scenario == "denied":
            files.chmod(0o500)
        try:
            with pytest.raises(DesktopRequestError) as refused:
                await service.delete_entry(payload=request)
            assert refused.value.error.code == "trash_unavailable"
            assert source.read_bytes() == b"mine"
            assert not (files / source.name).exists()
            assert not list(trash_root.rglob("*.trashinfo"))
        finally:
            files.chmod(0o700)
