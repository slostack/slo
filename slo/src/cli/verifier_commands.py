"""Application services for `slo install` and `slo verifier update`.

Unlike most src/cli/*_commands.py modules, this one holds no Typer declarations: they live in
src/cli/app.py (`_install`, `verifier_app`) and dispatch through src/cli/typer_dispatch.py.
"""

from __future__ import annotations

from src.cli.pipx_git_install import PipxGitInstaller
from src.cli.verifier_registry import VerifierNotInstalledError, VerifierRegistry, VerifierRegistryEntry

__all__ = ["InstallVerifierAppService", "UpdateVerifiersAppService"]


class InstallVerifierAppService:
    """Install one registered verifier at its latest release."""

    def __init__(self, *, name: str, installer: PipxGitInstaller) -> None:
        """Take the verifier name and the installer that runs git and pipx."""
        self.name: str = name
        self.installer: PipxGitInstaller = installer

    def invoke(self) -> str:
        """Return the line to print, e.g. 'slo-python-verifier 0.1.0 installed'.

        Raises:
            UnknownVerifierError: name is not in the registry.
            PrerequisiteMissingError: pipx is not on PATH.
            PipxInstallError: a git or pipx step failed.
        """
        entry: VerifierRegistryEntry = VerifierRegistry.entry_named(name=self.name)
        self.installer.require_pipx()
        version: str = entry.install_latest(installer=self.installer)
        return f"{entry.name} {version} installed"


class UpdateVerifiersAppService:
    """Reinstall installed verifiers at their latest release; skip the rest."""

    def __init__(self, *, name: str | None, installer: PipxGitInstaller) -> None:
        """Take one verifier name, or None for all, and the installer."""
        self.name: str | None = name
        self.installer: PipxGitInstaller = installer

    def invoke(self) -> list[str]:
        """Return one output line per selected verifier, in registry order.

        Raises:
            UnknownVerifierError: name is not in the registry.
            PrerequisiteMissingError: pipx is not on PATH.
            VerifierNotInstalledError: the named verifier is not installed.
            PipxInstallError: a git or pipx step failed; later verifiers are not touched.
        """
        entries: tuple[VerifierRegistryEntry, ...] = self._selected_entries()
        self.installer.require_pipx()
        return [self._update(entry=entry) for entry in entries]

    def _selected_entries(self) -> tuple[VerifierRegistryEntry, ...]:
        if self.name is None:
            return VerifierRegistry.ENTRIES
        return (VerifierRegistry.entry_named(name=self.name),)

    def _update(self, *, entry: VerifierRegistryEntry) -> str:
        previous: str | None = entry.installed_version(installer=self.installer)
        if previous is None:
            return self._not_installed(entry=entry)
        current: str = entry.install_latest(installer=self.installer)
        return f"{entry.name} updated: {previous} -> {current}"

    def _not_installed(self, *, entry: VerifierRegistryEntry) -> str:
        if self.name is not None:
            raise VerifierNotInstalledError(name=entry.name)
        return f"{entry.name} skipped (not installed)"
