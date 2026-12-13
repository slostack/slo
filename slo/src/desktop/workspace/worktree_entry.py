"""A confined entry and the held directory through which it can be changed."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import TracebackType
from typing import Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from config.logger import log_warning
from src.desktop.protocol import DesktopRequestError
from src.desktop.workspace.no_replace_rename import NoReplaceRenamer
from src.desktop.workspace.tombstones import DELETE_PREFIX, TombstoneSweeper
from src.desktop.workspace.trash import NodeTrash, TrashUnavailableError as TrashUnavailableError
from src.utils.directory_handle import DirectoryChangedError, DirectoryHandle, FileIdentityDAO

RenameOutcome = Literal["renamed", "stopped_halfway"]
RENAME_SWAP_PREFIX = ".slo-rename-"


class EntryRenameOutcomeDAO(BaseModel):
    """A rename completed, or the entry remains under a recoverable swap name."""

    model_config = ConfigDict(frozen=True)
    outcome: RenameOutcome
    recovery_name: str | None = None


class WorktreeEntry:
    """Own a bound parent; never follow the final name as a symlink."""

    def __init__(
        self,
        *,
        relative: str,
        name: str,
        parent_path: Path,
        parent_parts: tuple[str, ...],
        directory: DirectoryHandle,
    ) -> None:
        """Take ownership of the bound parent for the lifetime of the operation.

        Args:
            relative (str): The entry's worktree-relative POSIX path.
            name (str): The entry's final component.
            parent_path (Path): Resolved path of the entry's parent folder.
            parent_parts (tuple[str, ...]): Parent components relative to the worktree root.
            directory (DirectoryHandle): Open handle bound to the parent; closed by this entry.
        """
        self.relative = relative
        self.name = name
        self.parent_path = parent_path
        self.parent_parts = parent_parts
        self.directory = directory

    def __enter__(self) -> Self:
        """Use this entry through context exit."""
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        """Release the bound parent."""
        try:
            self.directory.close()
        except OSError as error:
            log_warning(msg="desktop_workspace_parent_close_failed", errno=error.errno)

    def status(self) -> os.stat_result | None:
        """Return the entry's no-follow status, or None if gone.

        Returns:
            os.stat_result | None: The entry's own status, or None when it does not exist.
        """
        return self.directory.entry_status(name=self.name)

    def require_status(self) -> os.stat_result:
        """Read entry status or report that the entry is gone.

        Returns:
            os.stat_result: The entry's own status.

        Raises:
            DesktopRequestError: ``file_not_found`` when the entry does not exist.
        """
        status = self.status()
        if status is None:
            raise DesktopRequestError(code="file_not_found", message="File not found.")
        return status

    def create_folder(self) -> None:
        """Create the folder through its bound parent without replacement."""
        self.directory.make_directory(name=self.name)

    def rename_to(self, *, target: WorktreeEntry, renamer: NoReplaceRenamer) -> EntryRenameOutcomeDAO:
        """Move directly between the two held parents, never replacing a target.

        Args:
            target (WorktreeEntry): The bound destination entry.
            renamer (NoReplaceRenamer): Performs the kernel-enforced exclusive rename.

        Returns:
            EntryRenameOutcomeDAO: Outcome ``renamed``.

        Raises:
            FileExistsError: The destination already exists.
            NoReplaceRenameUnsupportedError: Exclusive rename is unavailable on this node.
            OSError: The kernel refused the move.
        """
        renamer.rename(
            source_directory=self.directory,
            source_name=self.name,
            target_directory=target.directory,
            target_name=target.name,
        )
        return EntryRenameOutcomeDAO(outcome="renamed")

    def contains_parent_of(self, *, target: WorktreeEntry, status: os.stat_result) -> bool:
        """Check whether a directory contains the destination parent, including case aliases.

        Args:
            target (WorktreeEntry): The bound destination entry.
            status (os.stat_result): This entry's own status.

        Returns:
            bool: True when the target's parent is this folder or inside it.
        """
        if not stat.S_ISDIR(status.st_mode):
            return False
        source_parts = (*self.parent_parts, self.name)
        prefix = target.parent_parts[: len(source_parts)]
        if prefix == source_parts:
            return True
        if tuple(part.casefold() for part in prefix) != tuple(part.casefold() for part in source_parts):
            return False
        identity = FileIdentityDAO.of(status=status)
        depth = len(target.parent_parts) - len(source_parts)
        if depth == 0:
            return target.directory.identity() == identity
        try:
            with DirectoryHandle.open_walked(path=target.parent_path.parents[depth - 1]) as ancestor:
                return ancestor.identity() == identity
        except DirectoryChangedError:
            return False  # The kernel still refuses a move into the held source's own subtree.

    def is_case_alias_of(self, *, target: WorktreeEntry, status: os.stat_result) -> bool:
        """Test if the differently cased destination denotes this same entry.

        Args:
            target (WorktreeEntry): The bound destination entry.
            status (os.stat_result): This entry's own status.

        Returns:
            bool: True when the names differ only by case and resolve to one inode in one folder.
        """
        if (
            self.name == target.name
            or self.name.casefold() != target.name.casefold()
            or self.directory.identity() != target.directory.identity()
        ):
            return False
        target_status = target.status()
        return target_status is not None and FileIdentityDAO.of(status=status) == FileIdentityDAO.of(
            status=target_status
        )

    def rename_case_only(self, *, new_name: str, renamer: NoReplaceRenamer) -> EntryRenameOutcomeDAO:
        """Rename through a swap name; restore or report recovery if the second move fails.

        Args:
            new_name (str): The differently cased final name.
            renamer (NoReplaceRenamer): Performs the kernel-enforced exclusive rename.

        Returns:
            EntryRenameOutcomeDAO: ``renamed``, or ``stopped_halfway`` with the swap name when the
                entry could be neither finished nor restored.

        Raises:
            FileExistsError: The swap or final name is taken; the original name was restored.
            NoReplaceRenameUnsupportedError: Exclusive rename is unavailable; the original name was restored.
            OSError: The first move failed or the second failed and was undone.
        """
        swap: str = f"{RENAME_SWAP_PREFIX}{uuid4().hex}"
        directory = self.directory
        renamer.rename(
            source_directory=directory, source_name=self.name, target_directory=directory, target_name=swap
        )
        try:
            renamer.rename(
                source_directory=directory, source_name=swap, target_directory=directory, target_name=new_name
            )
        except Exception:
            try:
                renamer.rename(
                    source_directory=directory,
                    source_name=swap,
                    target_directory=directory,
                    target_name=self.name,
                )
            except Exception:
                return EntryRenameOutcomeDAO(outcome="stopped_halfway", recovery_name=swap)
            raise
        return EntryRenameOutcomeDAO(outcome="renamed")

    def remove_permanently(self, *, renamer: NoReplaceRenamer, sweeper: TombstoneSweeper) -> None:
        """Unlink a non-folder or commit a tombstone before starting its sweep.

        Args:
            renamer (NoReplaceRenamer): Performs the exclusive rename to the tombstone name.
            sweeper (TombstoneSweeper): Removes the tombstone in the background.

        Raises:
            DesktopRequestError: ``file_not_found`` when the entry is gone.
            FileExistsError: The tombstone name is taken.
            NoReplaceRenameUnsupportedError: Exclusive rename is unavailable on this node.
            OSError: The unlink or tombstone rename failed. A failed sweep start is logged, not raised.
        """
        if not stat.S_ISDIR(self.require_status().st_mode):
            self.directory.remove_file(name=self.name)
            return
        tombstone: str = f"{DELETE_PREFIX}{uuid4().hex}"
        renamer.rename(
            source_directory=self.directory,
            source_name=self.name,
            target_directory=self.directory,
            target_name=tombstone,
        )
        try:
            sweeper.remove_later(
                parent=self.directory.duplicate(),
                tombstone_name=tombstone,
                resolved_path=self.parent_path / tombstone,
            )
        except Exception as failure:
            log_warning(msg="desktop_workspace_tombstone_left", error_type=type(failure).__name__)

    def move_to_trash(self, *, trash: NodeTrash) -> None:
        """Give the node Trash the held source and the original path for metadata.

        Args:
            trash (NodeTrash): The node's Trash.

        Raises:
            DesktopRequestError: ``file_not_found`` when the entry is gone.
            TrashUnavailableError: The Trash refused the move; the entry is untouched.
        """
        trash.take(
            source=self.directory,
            name=self.name,
            status=self.require_status(),
            original_path=self.parent_path / self.name,
        )
