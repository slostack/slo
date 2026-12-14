"""The node-local catalog of supported language servers."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Self

from pydantic import JsonValue, ValidationError

from config.cfg import cfg
from src.desktop.language_servers.dao import (
    CatalogEntryDAO,
    CatalogFileDAO,
    InstallManifestDAO,
    InstallPlanDAO,
    InstallStepDAO,
    LanguageServerId,
    LanguageServerLanguage,
    LanguageServerSource,
    LanguageServerStatusDAO,
    LanguageServersStatusDAO,
    RootCandidateDAO,
)

__all__ = [
    "LanguageServerCatalog",
    "LanguageServerId",
    "LanguageServerLanguage",
    "LanguageServerNotInstalledError",
]

INSTALL_MANIFEST_NAME = "install.json"


class LanguageServerNotInstalledError(Exception):
    """Neither a managed nor a PATH executable is available."""


class LanguageServerCatalog:
    """Own catalog selection and command expansion without running any commands."""

    @classmethod
    def for_this_process(cls) -> Self:
        """Read the shipped catalog and bind it to this process's SLO_HOME."""
        catalog_path = Path(__file__).with_name("language_server_catalog.json")
        catalog_file = CatalogFileDAO.model_validate_json(catalog_path.read_bytes())
        slo_home = Path(cfg(key="SLO_HOME") or Path.home() / ".slo")
        return cls(
            entries=catalog_file.servers,
            catalog_version=catalog_file.catalog_version,
            slo_home=slo_home,
            library_source_suffixes=catalog_file.library_source_suffixes,
        )

    def __init__(
        self,
        *,
        entries: list[CatalogEntryDAO],
        catalog_version: int,
        slo_home: Path,
        library_source_suffixes: Mapping[LanguageServerLanguage, tuple[str, ...]],
        which: Callable[[str], str | None] = shutil.which,
        slo_python: str = sys.executable,
    ) -> None:
        """Bind validated entries to node-local paths and an executable lookup.

        Args:
            entries (list[CatalogEntryDAO]): Validated catalog entries, in display order.
            catalog_version (int): The catalog schema version reported in status.
            slo_home (Path): Root of managed installs (``<slo_home>/language-servers``).
            which (Callable[[str], str | None]): PATH lookup; never runs the executable.
            slo_python (str): Interpreter substituted for ``{slo_python}``.
        """
        self._entries: dict[LanguageServerId, CatalogEntryDAO] = {
            entry.server_id: entry.model_copy(deep=True) for entry in entries
        }
        self._entries_by_language: dict[LanguageServerLanguage, CatalogEntryDAO] = {
            language: entry for entry in self._entries.values() for language in entry.languages
        }
        self._catalog_version: int = catalog_version
        self._slo_home: Path = slo_home
        self._library_source_suffixes: dict[LanguageServerLanguage, tuple[str, ...]] = dict(
            library_source_suffixes
        )
        self._which: Callable[[str], str | None] = which
        self._slo_python: str = slo_python

    def status(self) -> LanguageServersStatusDAO:
        """Read current node availability and display commands in catalog order."""
        return LanguageServersStatusDAO(
            catalog_version=self._catalog_version,
            servers=[self._server_status(entry=entry) for entry in self._entries.values()],
        )

    def server_for(self, *, language: LanguageServerLanguage) -> CatalogEntryDAO:
        """Return the catalog entry for a supported language."""
        return self._entries_by_language[language].model_copy(deep=True)

    def install_dir(self, *, server_id: LanguageServerId) -> Path:
        """Return the managed directory without creating it."""
        return self._slo_home / "language-servers" / server_id

    def launch_argv(self, *, server_id: LanguageServerId) -> list[str]:
        """Return the managed argv, else the PATH argv.

        Args:
            server_id (LanguageServerId): The catalog server to launch.

        Returns:
            list[str]: The expanded launch command.

        Raises:
            LanguageServerNotInstalledError: Neither a managed nor a PATH executable exists.
        """
        entry = self._entries[server_id]
        argv = self._managed_launch_argv(entry=entry) or self._path_launch_argv(entry=entry)
        if argv is None:
            raise LanguageServerNotInstalledError(server_id)
        return argv

    def is_managed_ready(self, *, server_id: LanguageServerId) -> bool:
        """Check for a matching install manifest and an executable managed binary."""
        return self._managed_launch_argv(entry=self._entries[server_id]) is not None

    def install_plan(self, *, server_id: LanguageServerId) -> InstallPlanDAO:
        """Return ordered steps with expanded arguments, environment and display text."""
        entry = self._entries[server_id]
        expansion = self._command_expansion(entry=entry)
        home = str(Path.home())
        steps: list[InstallStepDAO] = []
        for step in entry.install_steps:
            argv = [arg.format_map(expansion) for arg in step.argv]
            environment = {name: value.format_map(expansion) for name, value in step.environment.items()}
            display = self._display_step(argv=argv, environment=environment, home=home)
            steps.append(InstallStepDAO(argv=argv, environment=environment, display=display))
        return InstallPlanDAO(steps=steps)

    def server_settings(self, *, server_id: LanguageServerId, worktree: Path) -> dict[str, JsonValue]:
        """Return default settings plus basedpyright's per-worktree interpreter, if found."""
        settings = self._entries[server_id].model_copy(deep=True).settings
        if server_id != "basedpyright":
            return settings
        python = self.python_interpreter(worktree=worktree)
        if python is not None:
            python_settings = settings.get("python")
            settings["python"] = {
                **(python_settings if isinstance(python_settings, dict) else {}),
                "pythonPath": str(python),
            }
        return settings

    def python_interpreter(self, *, worktree: Path, include_unusable: bool = False) -> Path | None:
        """Return the lexical interpreter in the preferred venv.

        Settings need a regular file. Root derivation also needs to see broken
        venvs so it can reject them rather than fall back to PATH.
        """
        for venv in (".venv", "venv"):
            interpreter: Path = worktree / venv / "bin/python"
            if include_unusable:
                if os.path.lexists(interpreter) or os.path.lexists(worktree / venv / "pyvenv.cfg"):
                    return interpreter
            elif interpreter.is_file():
                return interpreter
        return None

    def managed_library_candidate(self, *, server_id: LanguageServerId) -> RootCandidateDAO | None:
        """Describe the pinned basedpyright stubs; the root service authorizes the path."""
        subpath: str | None = self._entries[server_id].library_subpath
        if server_id != "basedpyright" or subpath is None or not self.is_managed_ready(server_id=server_id):
            return None
        install: Path = self.install_dir(server_id=server_id).absolute()
        if "{venv_python}" in subpath:
            try:
                matches: list[str] = [
                    folder.name
                    for folder in (install / "venv/lib").iterdir()
                    if re.fullmatch(r"python3\.[0-9]+", folder.name) and folder.is_dir()
                ]
            except OSError:
                return None
            if len(matches) != 1:
                return None
            subpath = subpath.replace("{venv_python}", matches[0])
        return RootCandidateDAO(kind="basedpyright_stubs", path=str(install / subpath), base=str(install))

    def is_library_source_name(self, *, language: LanguageServerLanguage, name: str) -> bool:
        """Match the request's final source name against the catalog, case-sensitively."""
        return name.endswith(self._library_source_suffixes.get(language, ()))

    def _server_status(self, *, entry: CatalogEntryDAO) -> LanguageServerStatusDAO:
        """Report managed, PATH or missing state in that priority order."""
        server_id = entry.server_id
        source: LanguageServerSource | None = None
        if self.is_managed_ready(server_id=server_id):
            source = "managed"
        elif self._path_launch_argv(entry=entry) is not None:
            source = "path"
        return LanguageServerStatusDAO(
            server_id=server_id,
            languages=list(entry.languages),
            state="installed" if source else "missing",
            source=source,
            installed_version=entry.pinned_version if source == "managed" else None,
            pinned_version=entry.pinned_version,
            install_command=" && ".join(
                step.display for step in self.install_plan(server_id=server_id).steps
            ),
            missing_prerequisites=self._missing_prerequisites(entry=entry) if source is None else [],
        )

    def _managed_launch_argv(self, *, entry: CatalogEntryDAO) -> list[str] | None:
        """Ignore incomplete or stale managed installs, even if they contain a binary."""
        manifest_path = self.install_dir(server_id=entry.server_id) / INSTALL_MANIFEST_NAME
        try:
            manifest = InstallManifestDAO.model_validate_json(manifest_path.read_bytes())
        except (OSError, ValidationError):
            return None
        if manifest.server_id != entry.server_id or manifest.version != entry.pinned_version:
            return None
        expansion = self._command_expansion(entry=entry)
        argv = [arg.format_map(expansion) for arg in entry.launch.managed_argv]
        executable = Path(argv[0])
        return argv if executable.is_file() and os.access(executable, os.X_OK) else None

    def _path_launch_argv(self, *, entry: CatalogEntryDAO) -> list[str] | None:
        """Look up the fallback executable without invoking it for a version check."""
        expansion = self._command_expansion(entry=entry)
        executable = self._which(entry.launch.path_executable.format_map(expansion))
        if executable is None:
            return None
        return [executable, *(arg.format_map(expansion) for arg in entry.launch.path_arguments)]

    def _missing_prerequisites(self, *, entry: CatalogEntryDAO) -> list[str]:
        """Return unavailable prerequisite executable names in catalog order."""
        expansion = self._command_expansion(entry=entry)
        required = [name.format_map(expansion) for name in entry.requires]
        return [name for name in required if self._which(name) is None]

    def _command_expansion(self, *, entry: CatalogEntryDAO) -> dict[str, str]:
        """Supply the node values available to command templates."""
        return {
            "install_dir": str(self.install_dir(server_id=entry.server_id)),
            "slo_python": self._slo_python,
            "pinned_version": entry.pinned_version,
        }

    @staticmethod
    def _display_step(*, argv: list[str], environment: dict[str, str], home: str) -> str:
        """Quote display arguments, abbreviating only paths at or below HOME."""

        home_prefix = home.rstrip("/") + "/"

        def quote(value: str) -> str:
            """Keep the tilde outside shell quotes so it still expands if copied."""
            if value == home:
                return "~"
            if value.startswith(home_prefix):
                return "~/" + shlex.quote(value.removeprefix(home_prefix))
            return shlex.quote(value)

        assignments = [f"{name}={quote(value)}" for name, value in environment.items()]
        return " ".join([*assignments, *(quote(arg) for arg in argv)])
