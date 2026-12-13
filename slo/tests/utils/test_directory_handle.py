"""Directory handles own real filesystem objects, not path spellings."""

import os
from pathlib import Path

import pytest

from src.utils.directory_handle import DirectoryChangedError, DirectoryHandle, NotARegularFileError


def test_1_a29_walk_and_open_never_follow_links(tmp_path: Path) -> None:
    """Reject unsafe walks, pin folder identity and never block on a FIFO."""
    root = tmp_path.resolve()
    folder = root / "folder"
    folder.mkdir()
    (folder / "entry").write_bytes(b"abc")
    (root / "link").symlink_to(folder)
    (folder / "dangling").symlink_to(folder / "missing")
    os.mkfifo(folder / "fifo")
    with pytest.raises(DirectoryChangedError):
        DirectoryHandle.open_walked(path=root / "link")
    with DirectoryHandle.open_walked(path=root) as parent:
        with pytest.raises(DirectoryChangedError):
            parent.open_directory(parts=("link",))
        with parent.open_directory(parts=("folder",), access="search") as search:
            assert search.status().st_ino == folder.stat().st_ino
            with pytest.raises(OSError):
                os.listdir(search.fileno())
        with parent.open_directory(parts=("folder",)) as held:
            identity = held.identity()
            folder.rename(root / "moved")
            folder.mkdir()
            assert held.identity() == identity
            assert held.status().st_ino != folder.stat().st_ino
            assert held.entry_status(name="dangling") is not None
            assert held.entry_status(name="missing") is None
            for name in ("", ".", "..", "folder/entry", "\x00"):
                with pytest.raises(ValueError):
                    held.entry_status(name=name)
            with pytest.raises(NotARegularFileError):
                held.open_regular_file(name="fifo")
            with pytest.raises(OSError):
                held.open_regular_file(name="dangling")
            with held.open_regular_file(name="entry") as opened:
                assert opened.status.st_size == 3
                assert opened.read(offset=1, size=2) == b"bc"
