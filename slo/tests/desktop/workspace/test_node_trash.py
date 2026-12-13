"""Trash tests exercise real directory handles and Linux metadata on Linux."""

import errno
import importlib.util
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from src.utils.directory_handle import DirectoryHandle
from tests.desktop.workspace.test_workspace_entry_operations import RenameFaults


@pytest.mark.parametrize(
    "failure,reason",
    [
        (0, None),
        (errno.EXDEV, "This entry is on a filesystem without a Trash."),
        (errno.EPERM, "This node does not let Slo use the Trash."),
        (errno.ENOTSUP, "This node's filesystem cannot move to the Trash safely."),
        (errno.EEXIST, "The Trash already holds entries with this name."),
    ],
)
def test_1_a11_trash_outcome_is_binary(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: int,
    reason: str | None,
) -> None:
    """A refusal does not move the source and removes only this attempt's metadata."""
    assert importlib.util.find_spec("src.desktop.workspace.trash") is not None
    from src.desktop.workspace.no_replace_rename import NoReplaceRenamer
    from src.desktop.workspace.trash import NodeTrash, TrashUnavailableError

    monkeypatch.setenv(name="XDG_DATA_HOME", value=str(tmp_path))
    trash_root = tmp_path / (".Trash" if sys.platform == "darwin" else "Trash")
    trash_root.mkdir()
    source = tmp_path / "a.txt"
    source.write_bytes(b"mine")
    files = trash_root
    earlier = None
    if sys.platform.startswith("linux"):
        files = trash_root / "files"
        (trash_root / "info").mkdir()
        earlier = trash_root / "info/a.txt.trashinfo"
        if failure != errno.EEXIST:
            earlier.write_bytes(b"previous metadata")
        else:
            earlier = None
    call = RenameFaults(failures={1: failure, 2: failure} if failure else {})
    trash = NodeTrash(home=tmp_path, renamer=NoReplaceRenamer(call=call))
    with DirectoryHandle.open_walked(path=tmp_path.resolve()) as parent:
        status = source.lstat()
        if reason is None:
            trash.take(source=parent, name=source.name, status=status, original_path=source)
            assert not source.exists()
            (moved,) = files.iterdir()
            assert moved.read_bytes() == b"mine"
        else:
            with pytest.raises(TrashUnavailableError) as refused:
                trash.take(source=parent, name=source.name, status=status, original_path=source)
            assert refused.value.reason == reason
            assert source.read_bytes() == b"mine"
            assert list(files.iterdir()) == []
            assert list((trash_root / "info").glob("*.trashinfo")) == ([earlier] if earlier else [])
    if earlier is not None:
        assert earlier.read_bytes() == b"previous metadata"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Requires Linux /dev/shm and Trash metadata")
def test_1_a41_devices_are_checked_before_any_trash_metadata(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second-device entry never reaches the rename or metadata write."""
    assert importlib.util.find_spec("src.desktop.workspace.trash") is not None
    from src.desktop.workspace.no_replace_rename import NoReplaceRenamer
    from src.desktop.workspace.trash import NodeTrash, TrashUnavailableError

    shm = Path("/dev/shm")
    if not shm.is_dir() or not os.access(shm, os.W_OK) or shm.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("/dev/shm is not a writable second device")
    monkeypatch.setenv(name="XDG_DATA_HOME", value=str(tmp_path))
    (tmp_path / "Trash").mkdir()
    call = RenameFaults()
    trash = NodeTrash(home=tmp_path, renamer=NoReplaceRenamer(call=call))
    with TemporaryDirectory(dir=shm) as folder:
        source = Path(folder) / "a.txt"
        source.write_bytes(b"mine")
        with DirectoryHandle.open_walked(path=source.parent.resolve()) as parent:
            with pytest.raises(TrashUnavailableError) as refused:
                trash.take(source=parent, name=source.name, status=source.lstat(), original_path=source)
        assert refused.value.reason == "This entry is on a filesystem without a Trash."
        assert source.read_bytes() == b"mine"
    assert call.calls == 0
    assert not list((tmp_path / "Trash").rglob("*.trashinfo"))
