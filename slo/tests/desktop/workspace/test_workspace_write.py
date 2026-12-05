"""``WorkspaceFileService.write_file`` never overwrites blindly (114.a.5 §6.3.4, D13).

Every write names the version it replaces, checked by sha256 against the file on disk, or requires that no
file exists. The session's ``session.json`` is written by the real history store and every file is real.
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
from typing import Literal, Optional

import pytest

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.desktop.protocol import DesktopRequestError
from src.desktop.workspace.dao import (
    FileVersionDAO,
    WorkspaceReadResultDAO,
    WorkspaceWritePayloadDAO,
    WorkspaceWriteResultDAO,
)
from src.desktop.workspace.limits import EDIT_MAX_BYTES
from tests.desktop.workspace.test_workspace_file_service import WorkspaceUnderTest, build_workspace


def version_of(*, path: Path) -> FileVersionDAO:
    """Describe a file as the editor loaded it: its stamp and the hash of its bytes.

    Args:
        path (Path): The file.

    Returns:
        FileVersionDAO: The version.
    """
    status: os.stat_result = path.stat()
    return FileVersionDAO(
        mtime_ns=status.st_mtime_ns,
        size_bytes=status.st_size,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


async def write(
    *,
    workspace: WorkspaceUnderTest,
    path: str,
    content: bytes,
    precondition: Literal["version_matches", "must_not_exist"] = "version_matches",
    expected_version: Optional[FileVersionDAO] = None,
) -> WorkspaceWriteResultDAO:
    """Ask the service to write, as the helper does for one ``workspace_write`` request.

    Args:
        workspace (WorkspaceUnderTest): The session and service.
        path (str): Path as the editor holds it.
        content (bytes): The new bytes.
        precondition (Literal["version_matches", "must_not_exist"]): The write's precondition.
        expected_version (Optional[FileVersionDAO]): The version the write replaces.

    Returns:
        WorkspaceWriteResultDAO: The written path and its new version.
    """
    return await workspace.service.write_file(
        payload=WorkspaceWritePayloadDAO(
            session_id=workspace.session_id,
            path=path,
            content_base64=base64.b64encode(content).decode("ascii"),
            precondition=precondition,
            expected_version=expected_version,
        )
    )


async def refusal_code_of(**write_options: object) -> str:
    """Run a write that must be refused and return its error code.

    Args:
        **write_options (object): The arguments of :func:`write`.

    Returns:
        str: The refusal's code.
    """
    with pytest.raises(DesktopRequestError) as refusal:
        await write(**write_options)  # type: ignore[arg-type]
    return refusal.value.error.code


@pytest.fixture
async def workspace(
    session_history_store: FilesystemSessionHistoryStore, tmp_path: Path
) -> WorkspaceUnderTest:
    """A session whose worktree holds ``src/app.ts``.

    Args:
        session_history_store (FilesystemSessionHistoryStore): Real store under the per-test SLO_HOME.
        tmp_path (Path): Per-test folder.

    Returns:
        WorkspaceUnderTest: The session and its service.
    """
    built: WorkspaceUnderTest = await build_workspace(
        history_store=session_history_store, root=tmp_path / "w"
    )
    built.write(relative="src/app.ts", content=b"const a = 1\n")
    return built


class TestVersionMatches:
    """``version_matches`` accepts only the bytes the editor loaded."""

    async def test_equal_content_writes(self, workspace: WorkspaceUnderTest) -> None:
        """The file the editor loaded is replaced."""
        target: Path = workspace.root / "src/app.ts"

        await write(
            workspace=workspace,
            path="src/app.ts",
            content=b"const a = 2\n",
            expected_version=version_of(path=target),
        )

        assert target.read_bytes() == b"const a = 2\n"

    async def test_touched_file_with_equal_content_writes(self, workspace: WorkspaceUnderTest) -> None:
        """A new mtime with the same bytes is not a change: the hash decides, not the stamp."""
        target: Path = workspace.root / "src/app.ts"
        loaded: FileVersionDAO = version_of(path=target)
        os.utime(target, ns=(loaded.mtime_ns + 7_000_000_000, loaded.mtime_ns + 7_000_000_000))

        await write(workspace=workspace, path="src/app.ts", content=b"mine\n", expected_version=loaded)

        assert target.read_bytes() == b"mine\n"

    async def test_changed_content_is_file_changed(self, workspace: WorkspaceUnderTest) -> None:
        """An agent edit after the load refuses the write and keeps the agent's bytes."""
        target: Path = workspace.root / "src/app.ts"
        loaded: FileVersionDAO = version_of(path=target)
        target.write_bytes(b"const agent = 1\n")

        code: str = await refusal_code_of(
            workspace=workspace, path="src/app.ts", content=b"mine\n", expected_version=loaded
        )

        assert code == "file_changed"
        assert target.read_bytes() == b"const agent = 1\n"

    async def test_changed_content_with_an_equal_stamp_is_file_changed(
        self, workspace: WorkspaceUnderTest
    ) -> None:
        """A same-size edit whose mtime is forced back (a coarse-mtime filesystem) is still caught."""
        target: Path = workspace.root / "src/app.ts"
        loaded: FileVersionDAO = version_of(path=target)
        target.write_bytes(b"const b = 1\n")
        os.utime(target, ns=(loaded.mtime_ns, loaded.mtime_ns))
        assert (target.stat().st_mtime_ns, target.stat().st_size) == (loaded.mtime_ns, loaded.size_bytes)

        code: str = await refusal_code_of(
            workspace=workspace, path="src/app.ts", content=b"mine\n", expected_version=loaded
        )

        assert code == "file_changed"
        assert target.read_bytes() == b"const b = 1\n"

    async def test_returned_version_equals_a_fresh_read(self, workspace: WorkspaceUnderTest) -> None:
        """The version the save returns is the version the next read reports, so the next save matches it."""
        target: Path = workspace.root / "src/app.ts"

        written: WorkspaceWriteResultDAO = await write(
            workspace=workspace,
            path="./src/app.ts",
            content=b"const a = 3\n",
            expected_version=version_of(path=target),
        )
        _content, chunks = await workspace.read_whole(path="src/app.ts")
        fresh: WorkspaceReadResultDAO = chunks[0]

        assert written.path == "src/app.ts"
        assert written.version == fresh.version
        assert written.version == version_of(path=target)


class TestMustNotExist:
    """``must_not_exist`` creates a file and never replaces one."""

    async def test_creates_a_new_file(self, workspace: WorkspaceUnderTest) -> None:
        """A missing file in an existing folder is created."""
        await write(workspace=workspace, path="src/new.ts", content=b"new\n", precondition="must_not_exist")

        assert (workspace.root / "src/new.ts").read_bytes() == b"new\n"

    async def test_existing_file_is_file_changed(self, workspace: WorkspaceUnderTest) -> None:
        """A file that appeared meanwhile is never replaced."""
        code: str = await refusal_code_of(
            workspace=workspace, path="src/app.ts", content=b"mine\n", precondition="must_not_exist"
        )

        assert code == "file_changed"
        assert (workspace.root / "src/app.ts").read_bytes() == b"const a = 1\n"

    async def test_missing_folder_is_file_not_found(self, workspace: WorkspaceUnderTest) -> None:
        """A new file needs its folder; the helper does not create folders."""
        code: str = await refusal_code_of(
            workspace=workspace, path="src/gone/new.ts", content=b"x\n", precondition="must_not_exist"
        )

        assert code == "file_not_found"


class TestRefusals:
    """Content and path rules refuse before anything is written."""

    async def test_content_over_the_edit_limit_is_file_too_large(self, workspace: WorkspaceUnderTest) -> None:
        """One byte over 1 MiB is refused."""
        target: Path = workspace.root / "src/app.ts"

        code: str = await refusal_code_of(
            workspace=workspace,
            path="src/app.ts",
            content=b"a" * (EDIT_MAX_BYTES + 1),
            expected_version=version_of(path=target),
        )

        assert code == "file_too_large"

    async def test_invalid_utf8_is_file_read_only(self, workspace: WorkspaceUnderTest) -> None:
        """The editor only writes text it decoded, so bytes that are not UTF-8 are refused."""
        target: Path = workspace.root / "src/app.ts"

        code: str = await refusal_code_of(
            workspace=workspace,
            path="src/app.ts",
            content=b"\xff\xfe",
            expected_version=version_of(path=target),
        )

        assert code == "file_read_only"

    async def test_escape_is_path_outside_worktree(
        self, workspace: WorkspaceUnderTest, tmp_path: Path
    ) -> None:
        """A path leaving the worktree is refused and nothing outside is created."""
        code: str = await refusal_code_of(
            workspace=workspace, path="../outside.ts", content=b"x\n", precondition="must_not_exist"
        )

        assert code == "path_outside_worktree"
        assert not (tmp_path / "outside.ts").exists()
