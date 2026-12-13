"""Sweep committed folder deletions without delaying the operation response."""

from __future__ import annotations

import shutil
from pathlib import Path
from threading import Thread
from typing import Callable, Protocol

from config.logger import log_warning
from src.utils.directory_handle import DirectoryHandle

DELETE_PREFIX = ".slo-delete-"


def is_reserved_entry_name(*, name: str) -> bool:
    """Identify names reserved for invisible delete tombstones.

    Args:
        name (str): An entry name.

    Returns:
        bool: True when the name starts with the tombstone prefix.
    """
    return name.startswith(DELETE_PREFIX)


class SweepStarter(Protocol):
    """Start a sweep or raise before it can run."""

    def __call__(self, *, sweep: Callable[[], None]) -> None:
        """Transfer execution to the background.

        Args:
            sweep (Callable[[], None]): The removal to run.
        """
        ...


def _start_daemon_thread(*, sweep: Callable[[], None]) -> None:
    """Start bounded-lifetime work that will not hold the helper open on exit."""
    Thread(target=sweep, name="desktop-workspace-tombstone", daemon=True).start()


class TombstoneSweeper:
    """Own the duplicate parent until the committed tombstone is swept."""

    def __init__(self, *, start: SweepStarter = _start_daemon_thread) -> None:
        """Use a daemon thread unless a starter is supplied.

        Args:
            start (SweepStarter): Starts the background sweep; a daemon thread by default.
        """
        self._start: SweepStarter = start

    def remove_later(self, *, parent: DirectoryHandle, tombstone_name: str, resolved_path: Path) -> None:
        """Take ownership of parent, closing it even if startup fails.

        Args:
            parent (DirectoryHandle): Duplicate of the folder holding the tombstone; closed after the sweep.
            tombstone_name (str): Name of the committed tombstone inside parent.
            resolved_path (Path): Resolved tombstone path, used only where descriptor-relative removal is unavailable.

        Raises:
            BaseException: Whatever the starter raised; parent is closed first.
        """
        try:
            self._start(
                sweep=lambda: _sweep(
                    parent=parent, tombstone_name=tombstone_name, resolved_path=resolved_path
                )
            )
        except BaseException:
            parent.close()
            raise


def _sweep(*, parent: DirectoryHandle, tombstone_name: str, resolved_path: Path) -> None:
    """Remove a tombstone without following links on supported platforms."""
    try:
        with parent:
            if shutil.rmtree.avoids_symlink_attacks:
                shutil.rmtree(tombstone_name, dir_fd=parent.fileno())
            else:
                shutil.rmtree(resolved_path)
    except Exception as failure:
        log_warning(msg="desktop_workspace_tombstone_left", error_type=type(failure).__name__)
