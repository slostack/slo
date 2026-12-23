"""The verifiers slo can install, and the failures of installing them. No check logic."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import ClassVar, Final, Literal, Sequence

from src.cli.pipx_git_install import NoReleaseTagError, PipxGitInstaller, PipxGitSource

__all__ = [
    "PYTHON_VERIFIER",
    "PYTHON_VERIFIER_REPO_URL",
    "PipxInstallError",
    "UnknownVerifierError",
    "VerifierDistributionError",
    "VerifierNotInstalledError",
    "VerifierRegistry",
    "VerifierRegistryEntry",
]

PYTHON_VERIFIER_REPO_URL: Final[str] = "https://gitlab.com/slo-stack/slo-verifier.git"  # to confirm


class VerifierDistributionError(Exception):
    """Base of every verifier install/update failure; the CLI exits 1."""


class UnknownVerifierError(VerifierDistributionError):
    """The name is not in the registry."""

    def __init__(self, *, name: str, known: Sequence[str]) -> None:
        """List the known names."""
        super().__init__(f"unknown verifier '{name}'; known verifiers: {', '.join(known)}")


class VerifierNotInstalledError(VerifierDistributionError):
    """A named update of a verifier pipx does not list."""

    def __init__(self, *, name: str) -> None:
        """Say how to install it."""
        super().__init__(f"{name} is not installed; run: slo install {name}")


class PipxInstallError(VerifierDistributionError):
    """A git or pipx step failed."""

    def __init__(self, *, name: str, reason: str) -> None:
        """Name the verifier and the reason."""
        super().__init__(f"could not install {name}: {reason}")


_INSTALL_FAILURES: Final = (
    NoReleaseTagError,
    subprocess.CalledProcessError,
    subprocess.TimeoutExpired,
    OSError,
    ValueError,
)


def _failure_reason(*, error: Exception) -> str:
    """One short, token-free sentence for a failed install step."""
    match error:
        case subprocess.CalledProcessError(cmd=cmd, returncode=code):
            return f"'{' '.join(cmd[:2])}' exited with code {code}"
        case subprocess.TimeoutExpired(cmd=cmd, timeout=seconds):
            return f"'{' '.join(cmd[:2])}' timed out after {seconds:g} s"
        case OSError(filename=filename, strerror=strerror):
            return f"could not start '{filename}': {strerror}"
        case ValueError():
            return "pipx list --json returned unreadable output"
        case _:
            return str(error)


@dataclass(frozen=True)
class VerifierRegistryEntry:
    """One installable verifier; ``name`` is also its pipx package and executable."""

    name: str
    language: Literal["python"]
    install_method: Literal["pipx-git"]
    repo_url: str
    subdirectory: str

    def install_latest(self, *, installer: PipxGitInstaller) -> str:
        """Install this verifier at its latest release tag.

        Args:
            installer: Runs git and pipx.

        Returns:
            The version pipx now lists.

        Raises:
            PipxInstallError: A git or pipx step failed.
        """
        try:
            tag: str = installer.latest_release_tag(repo_url=self.repo_url)
            installer.install(
                source=PipxGitSource(repo_url=self.repo_url, subdirectory=self.subdirectory), ref=tag
            )
            version: str | None = installer.installed_version(package=self.name)
        except _INSTALL_FAILURES as error:
            raise PipxInstallError(name=self.name, reason=_failure_reason(error=error)) from error
        if version is None:
            raise PipxInstallError(name=self.name, reason="pipx does not list it after a successful install")
        return version

    def installed_version(self, *, installer: PipxGitInstaller) -> str | None:
        """Return the installed version, or None when pipx does not list this verifier.

        Raises:
            PipxInstallError: ``pipx list`` failed.
        """
        try:
            return installer.installed_version(package=self.name)
        except _INSTALL_FAILURES as error:
            raise PipxInstallError(name=self.name, reason=_failure_reason(error=error)) from error


PYTHON_VERIFIER: Final[VerifierRegistryEntry] = VerifierRegistryEntry(
    name="slo-python-verifier",
    language="python",
    install_method="pipx-git",
    repo_url=PYTHON_VERIFIER_REPO_URL,
    subdirectory="python",
)


class VerifierRegistry:
    """The verifiers slo can install."""

    ENTRIES: ClassVar[tuple[VerifierRegistryEntry, ...]] = (PYTHON_VERIFIER,)

    @classmethod
    def entry_named(cls, *, name: str) -> VerifierRegistryEntry:
        """Return the entry called ``name``.

        Raises:
            UnknownVerifierError: No entry has that name.
        """
        for entry in cls.ENTRIES:
            if entry.name == name:
                return entry
        raise UnknownVerifierError(name=name, known=[entry.name for entry in cls.ENTRIES])
