"""The kernel owns destination exclusion; unavailable primitives fail closed."""

import errno
import importlib.util
from pathlib import Path

import pytest

from src.utils.directory_handle import DirectoryHandle


@pytest.mark.parametrize(
    "failure", [None, errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, "sunos"]
)
def test_1_a17_no_replace_rename(tmp_path: Path, failure: int | str | None) -> None:
    """Use real kernel exclusion or verify a refusal with both entries unchanged."""
    assert importlib.util.find_spec("src.desktop.workspace.no_replace_rename") is not None
    from src.desktop.workspace.no_replace_rename import NoReplaceRenamer, NoReplaceRenameUnsupportedError

    source, target = tmp_path / "src", tmp_path / "dst"
    source.write_bytes(b"source")
    target.write_bytes(b"target")

    def failed_call(*, source_fd: int, source_name: bytes, target_fd: int, target_name: bytes) -> int:
        """Return the chosen kernel errno instead of changing the filesystem."""
        assert isinstance(failure, int)
        return failure

    renamer = (
        NoReplaceRenamer(call=failed_call)
        if isinstance(failure, int)
        else NoReplaceRenamer(platform=failure) if failure else NoReplaceRenamer()
    )
    with DirectoryHandle.open_walked(path=tmp_path.resolve()) as handle:
        with pytest.raises(FileExistsError if failure is None else NoReplaceRenameUnsupportedError):
            renamer.rename(
                source_directory=handle, source_name="src", target_directory=handle, target_name="dst"
            )
        assert source.read_bytes() == b"source"
        assert target.read_bytes() == b"target"
        if failure is None:
            target.unlink()
            renamer.rename(
                source_directory=handle, source_name="src", target_directory=handle, target_name="dst"
            )
            assert not source.exists()
            assert target.read_bytes() == b"source"
            with pytest.raises(ValueError):
                renamer.rename(
                    source_directory=handle, source_name="../dst", target_directory=handle, target_name="src"
                )
