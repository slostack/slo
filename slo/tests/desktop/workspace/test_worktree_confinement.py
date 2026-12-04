"""WorktreeConfinement decides which user-supplied paths the desktop editor may touch (114.a.4 §6.3.2).

Every case runs against real directories, files and symlinks under ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.desktop.protocol import DesktopErrorCode, DesktopRequestError
from src.utils.worktree_path import ConfinedPathDAO, WorktreeConfinement


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    """Build a worktree with a source file, a .git folder and a sibling folder outside it.

    Args:
        tmp_path (Path): Pytest-owned directory.

    Returns:
        Path: The worktree root.
    """
    root: Path = tmp_path / "worktree"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.ts").write_text("export const app = 1\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "secret.txt").write_text("secret\n", encoding="utf-8")
    return root


def refusal_code(
    *, confinement: WorktreeConfinement, raw_path: str, must_exist: bool = True
) -> DesktopErrorCode:
    """Return the error code ``resolve_inside`` raises for one path.

    Args:
        confinement (WorktreeConfinement): Confinement under test.
        raw_path (str): Path as the user wrote it.
        must_exist (bool): Whether the path must already exist.

    Returns:
        DesktopErrorCode: The refusal's code.
    """
    with pytest.raises(DesktopRequestError) as refusal:
        confinement.resolve_inside(raw_path=raw_path, must_exist=must_exist)
    return refusal.value.error.code


class TestPathsInsideTheWorktree:
    """Paths that stay inside the worktree resolve to a normalised relative path."""

    def test_relative_path_inside_is_accepted(self, worktree: Path) -> None:
        """A plain relative path resolves under the real root."""
        confined: ConfinedPathDAO = WorktreeConfinement(root=worktree).resolve_inside(
            raw_path="src/app.ts", must_exist=True
        )

        assert confined.relative == "src/app.ts"
        assert confined.absolute == (worktree / "src" / "app.ts").resolve()

    def test_absolute_path_inside_is_accepted(self, worktree: Path) -> None:
        """An absolute path under the root is the same file as its relative spelling."""
        confined: ConfinedPathDAO = WorktreeConfinement(root=worktree).resolve_inside(
            raw_path=str(worktree / "src" / "app.ts"), must_exist=True
        )

        assert confined.relative == "src/app.ts"

    def test_dot_prefixed_spelling_is_normalised(self, worktree: Path) -> None:
        """``./src/app.ts`` names the same file as ``src/app.ts``."""
        confined: ConfinedPathDAO = WorktreeConfinement(root=worktree).resolve_inside(
            raw_path="./src/app.ts", must_exist=True
        )

        assert confined.relative == "src/app.ts"

    def test_symlink_to_inside_file_is_accepted(self, worktree: Path) -> None:
        """A symlink whose target stays inside resolves to the target."""
        (worktree / "link.ts").symlink_to(worktree / "src" / "app.ts")

        confined: ConfinedPathDAO = WorktreeConfinement(root=worktree).resolve_inside(
            raw_path="link.ts", must_exist=True
        )

        assert confined.relative == "src/app.ts"

    def test_new_file_under_existing_directory_is_accepted_when_it_need_not_exist(
        self, worktree: Path
    ) -> None:
        """A missing file whose parent exists inside the root is allowed for a create."""
        confined: ConfinedPathDAO = WorktreeConfinement(root=worktree).resolve_inside(
            raw_path="src/new.ts", must_exist=False
        )

        assert confined.relative == "src/new.ts"

    def test_tilde_is_a_plain_name(self, worktree: Path) -> None:
        """``~/x`` is not expanded to the home folder; it is a relative name that does not exist."""
        assert (
            refusal_code(confinement=WorktreeConfinement(root=worktree), raw_path="~/app.ts")
            == "file_not_found"
        )


class TestPathsThatEscape:
    """Every spelling that leaves the worktree is refused with path_outside_worktree."""

    def test_dot_dot_is_refused_even_when_it_stays_inside(self, worktree: Path) -> None:
        """``src/../src/app.ts`` stays inside, but any relative ``..`` is refused (parity with the TUI)."""
        code: DesktopErrorCode = refusal_code(
            confinement=WorktreeConfinement(root=worktree), raw_path="src/../src/app.ts"
        )

        assert code == "path_outside_worktree"

    def test_absolute_path_outside_is_refused(self, worktree: Path) -> None:
        """An absolute path to a sibling folder is refused."""
        code: DesktopErrorCode = refusal_code(
            confinement=WorktreeConfinement(root=worktree),
            raw_path=str(worktree.parent / "outside" / "secret.txt"),
        )

        assert code == "path_outside_worktree"

    def test_symlink_to_outside_file_is_refused(self, worktree: Path) -> None:
        """A symlink inside the root that points outside is refused after resolving."""
        (worktree / "escape.txt").symlink_to(worktree.parent / "outside" / "secret.txt")

        code: DesktopErrorCode = refusal_code(
            confinement=WorktreeConfinement(root=worktree), raw_path="escape.txt"
        )

        assert code == "path_outside_worktree"


class TestInvalidPaths:
    """Malformed paths and the .git folder are refused with path_invalid."""

    @pytest.mark.parametrize("raw_path", [".git", ".git/config", "a/.git/x"])
    def test_git_components_are_refused(self, worktree: Path, raw_path: str) -> None:
        """Any ``.git`` component is refused, whether or not it exists."""
        assert (
            refusal_code(confinement=WorktreeConfinement(root=worktree), raw_path=raw_path) == "path_invalid"
        )

    @pytest.mark.parametrize("raw_path", ["", "src/a\x00.ts", "src/a\n.ts", "a" * 4_097])
    def test_malformed_paths_are_refused(self, worktree: Path, raw_path: str) -> None:
        """Empty, NUL, newline and over-long paths are refused before touching the disk."""
        assert (
            refusal_code(confinement=WorktreeConfinement(root=worktree), raw_path=raw_path) == "path_invalid"
        )


class TestMissingPaths:
    """Missing files and folders are reported, not created."""

    def test_missing_file_is_not_found(self, worktree: Path) -> None:
        """A path that must exist and does not is file_not_found."""
        code: DesktopErrorCode = refusal_code(
            confinement=WorktreeConfinement(root=worktree), raw_path="src/missing.ts"
        )

        assert code == "file_not_found"

    def test_new_file_without_parent_is_not_found(self, worktree: Path) -> None:
        """A new file needs its parent directory to exist."""
        code: DesktopErrorCode = refusal_code(
            confinement=WorktreeConfinement(root=worktree), raw_path="nope/new.ts", must_exist=False
        )

        assert code == "file_not_found"

    def test_missing_root_is_workspace_unavailable(self, tmp_path: Path) -> None:
        """A worktree that no longer exists cannot confine anything."""
        with pytest.raises(DesktopRequestError) as refusal:
            WorktreeConfinement(root=tmp_path / "gone")

        assert refusal.value.error.code == "workspace_unavailable"
