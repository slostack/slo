"""``write_text_atomically`` replaces a file whole or not at all (114.a.5 §6.3.4, §8.9).

Every file is real, under ``tmp_path``. Only ``os.replace`` and ``os.fsync`` are passed in, through the
function's own seams, to simulate a failed rename and to see that the bytes were flushed to disk.
"""

from __future__ import annotations

import errno
import inspect
import os
import stat
from pathlib import Path

import pytest

from src.desktop.protocol import DesktopRequestError
from src.desktop.workspace.atomic_write import write_text_atomically
from src.utils.directory_handle import DirectoryHandle

_TEMP_PREFIX: str = ".slo-save-"


def no_check() -> None:
    """A precondition re-check that always passes."""


def mode_of(*, path: Path) -> int:
    """Return the permission bits of a file.

    Args:
        path (Path): The file.

    Returns:
        int: Permission bits only.
    """
    return stat.S_IMODE(path.stat().st_mode)


def temp_files_in(*, folder: Path) -> list[str]:
    """List leftover save temp files in a folder.

    Args:
        folder (Path): The folder.

    Returns:
        list[str]: Names starting with the temp prefix.
    """
    return [name for name in os.listdir(folder) if name.startswith(_TEMP_PREFIX)]


class TestReplacesWhole:
    """A successful write replaces the bytes and keeps what the file was."""

    def test_replaces_the_content(self, tmp_path: Path) -> None:
        """The target holds exactly the new bytes and no temp file is left."""
        target: Path = tmp_path / "a.ts"
        target.write_bytes(b"old\n")

        write_text_atomically(target=target, data=b"new text\n", mode=None, before_replace=no_check)

        assert target.read_bytes() == b"new text\n"
        assert temp_files_in(folder=tmp_path) == []

    def test_keeps_an_executable_mode(self, tmp_path: Path) -> None:
        """A 0o755 script stays 0o755 when the caller passes its mode."""
        target: Path = tmp_path / "run.sh"
        target.write_bytes(b"#!/bin/sh\n")
        target.chmod(0o755)

        write_text_atomically(
            target=target, data=b"#!/bin/sh\necho hi\n", mode=mode_of(path=target), before_replace=no_check
        )

        assert mode_of(path=target) == 0o755

    def test_new_file_gets_0644(self, tmp_path: Path) -> None:
        """A file that did not exist is created readable by everyone, not with mkstemp's 0o600."""
        target: Path = tmp_path / "new.ts"

        write_text_atomically(target=target, data=b"x\n", mode=None, before_replace=no_check)

        assert target.read_bytes() == b"x\n"
        assert mode_of(path=target) == 0o644

    def test_symlink_inside_the_root_is_followed_and_survives(self, tmp_path: Path) -> None:
        """Writing the resolved target of a link changes the linked file and leaves the link a link."""
        real: Path = tmp_path / "real.ts"
        real.write_bytes(b"old\n")
        link: Path = tmp_path / "link.ts"
        link.symlink_to(real)

        write_text_atomically(target=link.resolve(), data=b"new\n", mode=None, before_replace=no_check)

        assert link.is_symlink()
        assert real.read_bytes() == b"new\n"
        assert link.read_bytes() == b"new\n"

    def test_flushes_the_bytes_before_the_rename(self, tmp_path: Path) -> None:
        """The temp file's descriptor is fsynced before os.replace runs."""
        target: Path = tmp_path / "a.ts"
        target.write_bytes(b"old\n")
        events: list[str] = []

        def recording_fsync(descriptor: int) -> None:
            events.append("fsync")
            os.fsync(descriptor)

        def recording_replace(source: Path, destination: Path) -> None:
            events.append("replace")
            os.replace(source, destination)

        write_text_atomically(
            target=target,
            data=b"new\n",
            mode=None,
            before_replace=no_check,
            fsync=recording_fsync,
            replace=recording_replace,
        )

        assert events[:2] == ["fsync", "replace"]


class TestFailsSafe:
    """Any failure leaves the original byte-identical and removes the temp file."""

    def test_failed_rename_leaves_the_original_and_no_temp_file(self, tmp_path: Path) -> None:
        """os.replace raising keeps the target as it was and cleans up the same-folder temp file."""
        target: Path = tmp_path / "a.ts"
        target.write_bytes(b"original\n")
        temp_names: list[str] = []

        def failing_replace(source: Path, destination: Path) -> None:
            temp_names.append(Path(source).name)
            raise OSError("disk full")

        with pytest.raises(OSError):
            write_text_atomically(
                target=target, data=b"new\n", mode=None, before_replace=no_check, replace=failing_replace
            )

        assert target.read_bytes() == b"original\n"
        assert temp_names[0].startswith(_TEMP_PREFIX)
        assert temp_files_in(folder=tmp_path) == []

    def test_crash_after_the_temp_write_leaves_no_partial_target(self, tmp_path: Path) -> None:
        """An interruption between the temp write and the rename never touches the target."""
        target: Path = tmp_path / "a.ts"
        target.write_bytes(b"original\n")

        def interrupted() -> None:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            write_text_atomically(target=target, data=b"x" * 10_000, mode=None, before_replace=interrupted)

        assert target.read_bytes() == b"original\n"
        assert temp_files_in(folder=tmp_path) == []

    def test_failed_precondition_recheck_aborts_cleanly(self, tmp_path: Path) -> None:
        """A file_changed from the re-check leaves the target and removes the temp file."""
        target: Path = tmp_path / "a.ts"
        target.write_bytes(b"agent edit\n")

        def changed_meanwhile() -> None:
            raise DesktopRequestError(code="file_changed", message="The file changed on disk.")

        with pytest.raises(DesktopRequestError) as refusal:
            write_text_atomically(target=target, data=b"mine\n", mode=None, before_replace=changed_meanwhile)

        assert refusal.value.error.code == "file_changed"
        assert target.read_bytes() == b"agent edit\n"
        assert temp_files_in(folder=tmp_path) == []


@pytest.mark.parametrize("disposition", ["taken", "link", "link_unsupported"])
def test_1_a24_create_only_commit_refuses_a_taken_name(tmp_path: Path, disposition: str) -> None:
    """Use hard-link exclusion only when rename is unsupported, without a replacing fallback."""
    assert "commit" in inspect.signature(write_text_atomically).parameters
    from src.desktop.workspace.no_replace_rename import NoReplaceRenamer, NoReplaceRenameUnsupportedError

    root = tmp_path.resolve()
    target = root / "a.md"
    data = b"mine"
    if disposition == "taken":
        target.symlink_to(root / "missing")

    def unsupported_call(*, source_fd: int, source_name: bytes, target_fd: int, target_name: bytes) -> int:
        """Optionally let a real directory replace the temp before the hard-link attempt."""
        if disposition == "link_unsupported":
            os.unlink(source_name, dir_fd=source_fd)
            os.mkdir(source_name, dir_fd=source_fd)
        return errno.ENOTSUP

    with DirectoryHandle.open_walked(path=root) as directory:

        def create() -> os.stat_result | None:
            """Run the create-only commit with an unavailable rename primitive."""
            return write_text_atomically(
                target=target,
                data=data,
                mode=None,
                before_replace=no_check,
                commit="create_only",
                directory=directory,
                renamer=NoReplaceRenamer(call=unsupported_call),
            )

        if disposition == "taken":
            with pytest.raises(FileExistsError):
                create()
            assert target.is_symlink()
            assert not (root / "missing").exists()
        elif disposition == "link_unsupported":
            with pytest.raises(NoReplaceRenameUnsupportedError):
                create()
            assert not target.exists()
        else:
            status = create()
            assert status is not None and status.st_ino == target.stat().st_ino
            assert target.read_bytes() == data
            assert mode_of(path=target) == 0o644
    if disposition != "link_unsupported":
        assert temp_files_in(folder=root) == []


def test_1_a40_create_only_cleanup_failure_after_commit_is_done(tmp_path: Path) -> None:
    """A later directory at the vacated temp name cannot turn success into refusal."""
    assert "commit" in inspect.signature(write_text_atomically).parameters
    from src.desktop.workspace.no_replace_rename import NoReplaceRenamer

    class RenameThenReuseTemp(NoReplaceRenamer):
        def rename(
            self,
            *,
            source_directory: DirectoryHandle,
            source_name: str,
            target_directory: DirectoryHandle,
            target_name: str,
        ) -> None:
            """Commit through the real kernel, then occupy the old temp name."""
            super().rename(
                source_directory=source_directory,
                source_name=source_name,
                target_directory=target_directory,
                target_name=target_name,
            )
            source_directory.make_directory(name=source_name)

    target = tmp_path / "a.md"
    with DirectoryHandle.open_walked(path=tmp_path.resolve()) as directory:
        result = write_text_atomically(
            target=target,
            data=b"mine",
            mode=None,
            before_replace=no_check,
            commit="create_only",
            directory=directory,
            renamer=RenameThenReuseTemp(),
        )
    assert result is not None and result.st_ino == target.stat().st_ino
    assert target.read_bytes() == b"mine"
    (temp,) = tmp_path.glob(".slo-save-*")
    assert temp.is_dir()
