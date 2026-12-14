"""Paths for the owner's non-inheritable DesktopHelperInstanceLock.

The proxy and installer acquire these keys through DesktopHelperInstanceLock.acquire;
lock ownership excludes another owner, but does not imply group cleanup has finished.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.desktop.language_servers.dao import LanguageServerId, LanguageServerLanguage


def proxy_lock_path(*, slo_home: Path, worktree: Path, language: LanguageServerLanguage) -> Path:
    """Name the single proxy slot for this worktree and language."""
    key = hashlib.sha256(f"{worktree}\0{language}".encode(encoding="utf-8")).hexdigest()[:32]
    return slo_home / "run" / "lsp-proxy" / f"{key}.lock"


def install_lock_path(*, slo_home: Path, server_id: LanguageServerId) -> Path:
    """Name the single install slot for this server."""
    return slo_home / "run" / "lsp-install" / f"{server_id}.lock"
