"""How each install method checks its prerequisites, installs a verifier and reads its version."""

from __future__ import annotations

import re
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol

from src.cli.pipx_git_install import (
    CompletedCommand,
    PipxGitInstaller,
    PipxGitSource,
    PrerequisiteMissingError,
)

if TYPE_CHECKING:
    from src.cli.verifier_registry import VerifierRegistryEntry

__all__ = [
    "GitGoMethod",
    "InstallMethod",
    "InstallMethods",
    "InstallStepError",
    "PipxGitMethod",
    "ReleaseBuild",
]


class InstallStepError(ValueError):
    """An install step failed; the text is the reason shown to the user."""


class InstallMethod(Protocol):
    """One way to install a verifier. Failures are PrerequisiteMissingError or one of _INSTALL_FAILURES."""

    NOT_FOUND_AFTER_INSTALL: ClassVar[str]

    def require_prerequisites(self) -> None:
        """Raise PrerequisiteMissingError naming the first program missing from PATH."""
        ...

    def install_release(self, *, entry: VerifierRegistryEntry, tag: str) -> None:
        """Install entry at the release tag."""
        ...

    def installed_version(self, *, entry: VerifierRegistryEntry) -> str | None:
        """Return the installed version, or None when this method finds no installed copy."""
        ...


class PipxGitMethod:
    """pipx install from a git tag (the existing behaviour, unchanged)."""

    NOT_FOUND_AFTER_INSTALL: ClassVar[str] = "pipx does not list it after a successful install"

    def __init__(self, *, installer: PipxGitInstaller) -> None:
        """Keep the installer that runs git and pipx."""
        self.installer: PipxGitInstaller = installer

    def require_prerequisites(self) -> None:
        """Raise PrerequisiteMissingError when pipx is not on PATH."""
        self.installer.require_pipx()

    def install_release(self, *, entry: VerifierRegistryEntry, tag: str) -> None:
        """pipx install --force the entry's subdirectory at tag."""
        self.installer.install(
            source=PipxGitSource(repo_url=entry.repo_url, subdirectory=entry.subdirectory), ref=tag
        )

    def installed_version(self, *, entry: VerifierRegistryEntry) -> str | None:
        """Return the version pipx lists, or None; pipx must be on PATH, as today."""
        self.installer.require_pipx()  # as today: a missing pipx fails before `pipx list`
        return self.installer.installed_version(package=entry.name)


class ReleaseBuild:
    """The steps git-go and git-npm share: required programs, the clone of the release tag, one build step."""

    def __init__(self, *, installer: PipxGitInstaller) -> None:
        """Keep the installer: it owns the runner, the environment and the git environment."""
        self.installer: PipxGitInstaller = installer

    def require_programs(self, *, programs: Sequence[str]) -> None:
        """Raise PrerequisiteMissingError for the first program not on PATH.

        Args:
            programs (Sequence[str]): Program names, checked in order.

        Raises:
            PrerequisiteMissingError: A program is not on PATH.
        """
        for program in programs:
            if self.installer.runner.which(program=program) is None:
                raise PrerequisiteMissingError(program=program)

    @contextmanager
    def checkout(self, *, entry: VerifierRegistryEntry, tag: str) -> Iterator[Path]:
        """Yield the package folder in a shallow clone of the tag; delete the clone, also on failure.

        Raises:
            subprocess.CalledProcessError: git clone exited non-zero.
        """
        with tempfile.TemporaryDirectory(prefix="slo-verifier-") as workspace:
            source: Path = Path(workspace) / "src"
            clone: list[str] = ["git", "clone", "-c", "advice.detachedHead=false", "--quiet", "--depth", "1"]
            self.run(
                args=[*clone, "--branch", tag, entry.repo_url, str(source)],
                env=self.installer.git_environment(),
            )
            yield source / entry.subdirectory

    def run(
        self, *, args: list[str], env: Mapping[str, str] | None = None, capture_output: bool = False
    ) -> str:
        """Run one step and return its captured stdout.

        Args:
            args (list[str]): Program and arguments.
            env (Mapping[str, str] | None, optional): Child environment. Defaults to the installer's.
            capture_output (bool, optional): Capture stdout instead of streaming it. Defaults to False.

        Returns:
            str: Captured stdout; "" when not capturing.

        Raises:
            subprocess.CalledProcessError: The program exited non-zero.
            OSError: The program cannot be started.
        """
        completed: CompletedCommand = self.installer.runner.run(
            args=args, env=env or self.installer.environ, capture_output=capture_output, timeout_seconds=None
        )
        if completed.returncode != 0:
            raise subprocess.CalledProcessError(returncode=completed.returncode, cmd=args)
        return completed.stdout


class GitGoMethod:
    """Clone the release tag, `go install` the command into ~/.local/bin, delete the clone."""

    NOT_FOUND_AFTER_INSTALL: ClassVar[str] = "the binary is missing after a successful install"

    def __init__(self, *, build: ReleaseBuild, prefix: Path) -> None:
        """Keep the shared build steps; binaries go to prefix/bin (production: ~/.local/bin)."""
        self.build: ReleaseBuild = build
        self.bin_dir: Path = prefix / "bin"

    def require_prerequisites(self) -> None:
        """Raise PrerequisiteMissingError naming git or go, whichever is missing first."""
        self.build.require_programs(programs=("git", "go"))

    def install_release(self, *, entry: VerifierRegistryEntry, tag: str) -> None:
        """Build ./cmd/<entry.name> from the tag's <subdirectory> with GOBIN=bin_dir.

        Raises:
            subprocess.CalledProcessError: git clone or go install exited non-zero.
            OSError: git or go cannot be started.
        """
        environment: dict[str, str] = {**self.build.installer.environ, "GOBIN": str(self.bin_dir)}
        with self.build.checkout(entry=entry, tag=tag) as package:
            self.build.run(args=["go", "-C", str(package), "install", f"./cmd/{entry.name}"], env=environment)
        self.build.installer.warn_when_local_bin_missing()

    def installed_version(self, *, entry: VerifierRegistryEntry) -> str | None:
        """Run `<bin_dir>/<name> --version`; None when the file does not exist.

        Raises:
            InstallStepError: The output is not "<name> X.Y.Z".
            subprocess.CalledProcessError: The binary exited non-zero.
        """
        binary: Path = self.bin_dir / entry.name
        if not binary.is_file():
            return None
        output: str = self.build.run(args=[str(binary), "--version"], capture_output=True)
        match: re.Match[str] | None = re.fullmatch(rf"{re.escape(entry.name)} (\d+\.\d+\.\d+)\s*", output)
        if match is None:
            raise InstallStepError(f"{entry.name} --version returned unreadable output")
        return match[1]


class InstallMethods:
    """The install methods by name, plus the shared release-tag lookup."""

    def __init__(self, *, installer: PipxGitInstaller, by_name: Mapping[str, InstallMethod]) -> None:
        """Keep the installer for the tag lookup and the methods by install_method name."""
        self.installer: PipxGitInstaller = installer
        self.by_name: Mapping[str, InstallMethod] = by_name

    @classmethod
    def for_this_process(cls) -> InstallMethods:
        """Production wiring: real subprocesses, the live environment, prefix ~/.local."""
        return cls.with_prefix(installer=PipxGitInstaller.for_this_process(), prefix=Path.home() / ".local")

    @classmethod
    def with_prefix(cls, *, installer: PipxGitInstaller, prefix: Path) -> InstallMethods:
        """Build every method; tests pass a scripted installer and a temporary prefix."""
        build: ReleaseBuild = ReleaseBuild(installer=installer)
        return cls(
            installer=installer,
            by_name={
                "pipx-git": PipxGitMethod(installer=installer),
                "git-go": GitGoMethod(build=build, prefix=prefix),
            },
        )

    def method_for(self, *, entry: VerifierRegistryEntry) -> InstallMethod:
        """Return the method the entry names."""
        return self.by_name[entry.install_method]

    def latest_release_tag(self, *, repo_url: str) -> str:
        """Return the highest vX.Y.Z tag on repo_url (the existing git ls-remote lookup)."""
        return self.installer.latest_release_tag(repo_url=repo_url)
