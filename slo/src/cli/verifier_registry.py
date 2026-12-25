"""The verifiers slo can install, and the failures of installing them. No check logic."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import ClassVar, Final, Literal, Sequence

from src.cli.install_methods import InstallMethod, InstallMethods, InstallStepError
from src.cli.pipx_git_install import NoReleaseTagError

__all__ = [
    "GOLANG_VERIFIER",
    "PYTHON_VERIFIER",
    "TYPESCRIPT_VERIFIER",
    "VERIFIER_REPO_URL",
    "PYTHON_VERIFIER_REPO_URL",
    "PipxInstallError",
    "UnknownVerifierError",
    "VerifierDistributionError",
    "VerifierNotInstalledError",
    "VerifierRegistry",
    "VerifierRegistryEntry",
]

VERIFIER_REPO_URL: Final[str] = "https://gitlab.com/slostack/slo-verifier.git"
PYTHON_VERIFIER_REPO_URL: Final[str] = VERIFIER_REPO_URL  # kept: public name


class VerifierDistributionError(Exception):
    """Base of every verifier install/update failure; the CLI exits 1."""


class UnknownVerifierError(VerifierDistributionError):
    """The name is not in the registry."""

    def __init__(self, *, name: str, known: Sequence[str]) -> None:
        """List the known names."""
        super().__init__(f"unknown verifier '{name}'; known verifiers: {', '.join(known)}")


class VerifierNotInstalledError(VerifierDistributionError):
    """A named update of a verifier that is not installed."""

    def __init__(self, *, name: str) -> None:
        """Say how to install it."""
        super().__init__(f"{name} is not installed; run: slo install {name}")


class PipxInstallError(VerifierDistributionError):
    """An install step failed."""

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
        case InstallStepError():  # new; before ValueError, because it is one
            return str(error)
        case ValueError():
            return "pipx list --json returned unreadable output"
        case _:
            return str(error)


@dataclass(frozen=True)
class VerifierRegistryEntry:
    """One installable verifier; ``name`` is also its executable."""

    name: str
    language: Literal["python", "golang", "typescript"]
    install_method: Literal["pipx-git", "git-go", "git-npm"]
    repo_url: str
    subdirectory: str

    def install_latest(self, *, methods: InstallMethods) -> str:
        """Check prerequisites, install at the latest tag, return the installed version.

        Args:
            methods (InstallMethods): The install methods and the release-tag lookup.

        Returns:
            str: The version the method now finds.

        Raises:
            PrerequisiteMissingError: A program the method needs is not on PATH.
            PipxInstallError: A git, pipx, go, node or npm step failed, Node is too old,
                or the installed copy cannot be read.
        """
        method: InstallMethod = methods.method_for(entry=self)
        try:
            method.require_prerequisites()  # PrerequisiteMissingError is not in _INSTALL_FAILURES: the CLI prints it
            tag: str = methods.latest_release_tag(repo_url=self.repo_url)
            method.install_release(entry=self, tag=tag)
            version: str | None = method.installed_version(entry=self)
        except _INSTALL_FAILURES as error:
            raise PipxInstallError(name=self.name, reason=_failure_reason(error=error)) from error
        if version is None:
            raise PipxInstallError(name=self.name, reason=method.NOT_FOUND_AFTER_INSTALL)
        return version

    def installed_version(self, *, methods: InstallMethods) -> str | None:
        """Return the installed version, or None when the method finds no installed copy.

        Raises:
            PrerequisiteMissingError: pipx-git only: pipx is not on PATH.
            PipxInstallError: Reading the installed version failed.
        """
        try:
            return methods.method_for(entry=self).installed_version(entry=self)
        except _INSTALL_FAILURES as error:
            raise PipxInstallError(name=self.name, reason=_failure_reason(error=error)) from error


PYTHON_VERIFIER: Final[VerifierRegistryEntry] = VerifierRegistryEntry(
    name="slo-python-verifier",
    language="python",
    install_method="pipx-git",
    repo_url=VERIFIER_REPO_URL,
    subdirectory="python",
)
GOLANG_VERIFIER: Final[VerifierRegistryEntry] = VerifierRegistryEntry(
    name="slo-golang-verifier",
    language="golang",
    install_method="git-go",
    repo_url=VERIFIER_REPO_URL,
    subdirectory="golang",
)
TYPESCRIPT_VERIFIER: Final[VerifierRegistryEntry] = VerifierRegistryEntry(
    name="slo-typescript-verifier",
    language="typescript",
    install_method="git-npm",
    repo_url=VERIFIER_REPO_URL,
    subdirectory="typescript",
)


class VerifierRegistry:
    """The verifiers slo can install."""

    ENTRIES: ClassVar[tuple[VerifierRegistryEntry, ...]] = (
        PYTHON_VERIFIER,
        GOLANG_VERIFIER,
        TYPESCRIPT_VERIFIER,
    )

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
