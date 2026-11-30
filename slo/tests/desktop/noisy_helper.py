"""Test launcher for A7: the real helper whose finder writes to ``sys.stdout``.

Run as ``python -m tests.desktop.noisy_helper``. It composes the production helper with
one collaborator that behaves like a careless library printing while a request is served.
"""

from __future__ import annotations

import asyncio
import sys

from src.cli.desktop_commands import run_default_helper
from src.desktop.sessions.dao import LocalSessionSummaryDAO
from src.desktop.sessions.finder import LiveSessionFinder

__all__ = ["LibraryNoiseFinder", "NOISY_HELPER_ARGV"]

NOISY_HELPER_ARGV: tuple[str, ...] = (sys.executable, "-m", "tests.desktop.noisy_helper")


class LibraryNoiseFinder(LiveSessionFinder):
    """A finder that writes to stdout before answering, as a misbehaving library would."""

    async def list_sessions(self) -> list[LocalSessionSummaryDAO]:
        """Print to stdout and then answer the real session list.

        Returns:
            list[LocalSessionSummaryDAO]: The real finder's answer.
        """
        print("library noise on stdout", flush=True)
        sys.stdout.write("more library noise\n")
        sys.stdout.flush()
        return await super().list_sessions()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_default_helper(finder_class=LibraryNoiseFinder)))
