"""The one rule for a typed absolute folder path on this node (08.a.1 §3.4, §6.1).

``create_folder`` carried this rule inline until the folder check needed the same answer without
creating anything. It is extracted here so the check and the creation share one owner: the shape
rule (absolute, at most 4096 UTF-8 bytes, no control characters) and the blocking resolution
(strict resolve, is-dir, optional read/execute access). Nothing here writes, and no path is ever
logged or echoed into an error message: the desktop allowlists the fixed texts of
``FOLDER_CHECK_MESSAGES``.
"""

import asyncio
import errno
import os
import unicodedata
from pathlib import Path
from typing import Final

from src.desktop.protocol import DesktopRequestError

FOLDER_CHECK_MESSAGES: Final[dict[str, str]] = {
    "missing": "That folder does not exist on this node.",
    "not_a_folder": "That path is not a folder.",
    "unreadable": "That folder cannot be read.",
    "timeout": "The project folder did not answer in time. Try again.",
}
"""The wire messages of the folder check: fixed text, never a path (the desktop allowlists them)."""

FOLDER_PATH_MAX_BYTES: Final[int] = 4096

PROJECT_FOLDER_RESERVE_BUDGET_SECONDS: float = 2.0
"""Upper bound on the reserve-time project-home check, so a hung filesystem never holds the serial request loop."""

PROJECT_HOME_SHAPE_MESSAGE: Final[str] = (
    "Enter the full path of an existing folder, starting with /. ~ is not expanded."
)


class ExistingFolderRule:
    """The one rule for a typed absolute folder path on this node (moved out of create_folder)."""

    @staticmethod
    def normalized(*, text: str) -> str:
        """Strip, then refuse a non-absolute path, more than 4096 UTF-8 bytes or control characters.

        Args:
            text (str): The typed folder path, before any I/O.

        Returns:
            str: The stripped path.

        Raises:
            DesktopRequestError: ``invalid_request`` with the existing project-home message.
        """
        stripped: str = text.strip()
        if (
            not stripped.startswith("/")
            or len(stripped.encode("utf-8")) > FOLDER_PATH_MAX_BYTES
            or any(unicodedata.category(char) == "Cc" for char in stripped)
        ):
            raise DesktopRequestError(code="invalid_request", message=PROJECT_HOME_SHAPE_MESSAGE)
        return stripped

    @staticmethod
    def resolved(*, text: str, require_access: bool) -> Path:
        """Blocking: ``Path.resolve(strict=True)``, then is-dir, then (only when ``require_access``)
        ``os.access(path, os.R_OK | os.X_OK)``. Call it inside a worker thread.

        Args:
            text (str): A normalized absolute path.
            require_access (bool): True also requires read and execute access (a session's folder).

        Returns:
            Path: The canonical path, symlinks resolved.

        Raises:
            FileNotFoundError: missing.  NotADirectoryError: not a folder.
            PermissionError: no read/execute access.
            OSError: any other failure, including a symlink loop (``ELOOP``, path-free message).
            ValueError: an embedded NUL or similar.
        """
        try:
            project: Path = Path(text).resolve(strict=True)
        except RuntimeError:  # Python 3.11 reports a symlink loop so; the message would carry the path.
            raise OSError(errno.ELOOP, "symlink loop") from None
        if not project.is_dir():
            raise NotADirectoryError("project home is not a directory")
        if require_access and not os.access(project, os.R_OK | os.X_OK):
            raise PermissionError("project folder cannot be read")
        return project

    @staticmethod
    async def resolve(*, text: str, require_access: bool) -> Path:
        """Run ``resolved`` in a thread under PROJECT_FOLDER_RESERVE_BUDGET_SECONDS (folder check only).

        Args:
            text (str): A normalized absolute path.
            require_access (bool): True also requires read and execute access.

        Returns:
            Path: The canonical path, symlinks resolved.

        Raises:
            DesktopRequestError: ``project_folder_unavailable`` with one of the four
                ``FOLDER_CHECK_MESSAGES`` (missing, not a folder, cannot be read, no answer in time).
        """
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(ExistingFolderRule.resolved, text=text, require_access=require_access),
                timeout=PROJECT_FOLDER_RESERVE_BUDGET_SECONDS,
            )
        except TimeoutError:
            raise DesktopRequestError(
                code="project_folder_unavailable", message=FOLDER_CHECK_MESSAGES["timeout"]
            ) from None
        except FileNotFoundError:
            raise DesktopRequestError(
                code="project_folder_unavailable", message=FOLDER_CHECK_MESSAGES["missing"]
            ) from None
        except NotADirectoryError:
            raise DesktopRequestError(
                code="project_folder_unavailable", message=FOLDER_CHECK_MESSAGES["not_a_folder"]
            ) from None
        except PermissionError:
            raise DesktopRequestError(
                code="project_folder_unavailable", message=FOLDER_CHECK_MESSAGES["unreadable"]
            ) from None
        except (OSError, ValueError):
            raise DesktopRequestError(
                code="project_folder_unavailable", message=FOLDER_CHECK_MESSAGES["missing"]
            ) from None
