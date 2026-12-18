"""Shared fixtures for agent process tests."""

from __future__ import annotations

import os
import pty
import select
import tty
from collections.abc import Iterator

import pytest


class UserTerminal:
    """A disposable terminal standing in for the keyboard Slo reads from.

    Pytest replaces stdin with ``/dev/null``, which would hide an inherited-stdin
    bug. This object puts a real terminal on file descriptor 0 instead.
    """

    def __init__(self, *, keyboard_fd: int) -> None:
        """Bind the keyboard side of the terminal.

        Args:
            keyboard_fd (int): Pty master; bytes written here are key presses.
        """
        self._keyboard_fd: int = keyboard_fd

    def type_keys(self, *, keys: str) -> None:
        """Press ``keys`` on the keyboard.

        Args:
            keys (str): Characters to type.
        """
        os.write(self._keyboard_fd, keys.encode())

    def unread_keys(self) -> str:
        """Return the keys still waiting for Slo.

        Returns:
            str: Typed characters that no other process consumed.
        """
        waiting: bytes = b""
        while select.select([0], [], [], 0.1)[0]:
            waiting += os.read(0, 1024)
        return waiting.decode()


@pytest.fixture
def user_terminal() -> Iterator[UserTerminal]:
    """Put a test-owned terminal on stdin and restore the original afterwards.

    Yields:
        UserTerminal: Keyboard and unread-key view of the terminal.
    """
    keyboard_fd, terminal_fd = pty.openpty()
    tty.setraw(terminal_fd)
    original_stdin_fd: int = os.dup(0)
    os.dup2(terminal_fd, 0)
    try:
        yield UserTerminal(keyboard_fd=keyboard_fd)
    finally:
        os.dup2(original_stdin_fd, 0)
        for fd in (original_stdin_fd, terminal_fd, keyboard_fd):
            os.close(fd)
