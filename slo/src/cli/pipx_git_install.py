"""pipx install of a Python program from a git release tag.

Shared by ``slo update`` and ``slo install <verifier>``. Stdlib and ``config.cfg``
only, because ``update.py`` must stay usable from minimal contexts.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Mapping, Protocol, Sequence

from config.cfg import cfg as _cfg

__all__ = [
    "CommandRunner",
    "CompletedCommand",
    "NoReleaseTagError",
    "PipxGitInstaller",
    "PipxGitSource",
    "PrerequisiteMissingError",
    "SubprocessCommandRunner",
]


@dataclass(frozen=True)
class CompletedCommand:
    """One finished program run."""

    returncode: int
    stdout: str


class CommandRunner(Protocol):
    """Runs external programs for PipxGitInstaller. Production: SubprocessCommandRunner."""

    def run(
        self,
        *,
        args: Sequence[str],
        env: Mapping[str, str],
        capture_output: bool,
        timeout_seconds: float | None,
    ) -> CompletedCommand:
        """Run args; never raise for a non-zero exit. Raises TimeoutExpired / OSError like subprocess.run."""
        ...

    def which(self, *, program: str) -> str | None:
        """Return the program's path on PATH, or None."""
        ...


class SubprocessCommandRunner:
    """The production runner: subprocess.run with text I/O and check=False."""

    def run(
        self,
        *,
        args: Sequence[str],
        env: Mapping[str, str],
        capture_output: bool,
        timeout_seconds: float | None,
    ) -> CompletedCommand:
        """Run one program.

        Args:
            args: Program and arguments.
            env: The complete environment of the child.
            capture_output: Capture stdout instead of streaming to the terminal.
            timeout_seconds: Kill the child after this long; ``None`` waits.

        Returns:
            The exit status and captured stdout.

        Raises:
            subprocess.TimeoutExpired: The deadline passed.
            OSError: The program cannot be started.
        """
        completed: subprocess.CompletedProcess[str] = subprocess.run(
            list(args),
            env=dict(env),
            text=True,
            capture_output=capture_output,
            timeout=timeout_seconds,
            check=False,
        )
        return CompletedCommand(returncode=completed.returncode, stdout=completed.stdout or "")

    def which(self, *, program: str) -> str | None:
        """Return the program's path on PATH, or None."""
        return shutil.which(program)


@dataclass(frozen=True)
class PipxGitSource:
    """Where a package comes from; ``repo_url`` never contains a token."""

    repo_url: str
    subdirectory: str
    package_index_url: str = ""

    def requirement(self, *, ref: str) -> str:
        """Return the pip VCS requirement git+<url>@<ref>[#subdirectory=<dir>]."""
        spec: str = f"git+{self.repo_url}@{ref}"
        return f"{spec}#subdirectory={self.subdirectory}" if self.subdirectory else spec


class PrerequisiteMissingError(Exception):
    """A program the installer needs is not on PATH."""

    def __init__(self, *, program: str) -> None:
        """Name the missing program."""
        self.program: str = program
        super().__init__(
            f"{program} is required but was not found on PATH; install {program}, then re-run this command"
        )


class NoReleaseTagError(Exception):
    """A reachable repository has no vX.Y.Z tag."""

    def __init__(self, *, repo_url: str) -> None:
        """Name the repository."""
        self.repo_url: str = repo_url
        super().__init__(f"no vX.Y.Z release tags found on {repo_url}")


class PipxGitInstaller:
    """The one owner of 'pipx install a package from a git release tag'."""

    REMOTE_TIMEOUT_SECONDS: ClassVar[int] = 30
    PINNED_PYTHON_VERSION: ClassVar[str] = "3.11.7"  # keep equal to SLO_PYTHON_VERSION in install.sh
    _VERSION_TAG_RE: ClassVar[re.Pattern[str]] = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")

    def __init__(self, *, runner: CommandRunner, environ: Mapping[str, str]) -> None:
        """Run programs through ``runner`` with environments derived from ``environ``."""
        self.runner: CommandRunner = runner
        self.environ: Mapping[str, str] = environ

    @classmethod
    def for_this_process(cls) -> PipxGitInstaller:
        """Production wiring: real subprocesses, the live os.environ."""
        return cls(runner=SubprocessCommandRunner(), environ=os.environ)

    def require_pipx(self) -> None:
        """Ensure pipx is on PATH.

        Raises:
            PrerequisiteMissingError: pipx is not on PATH.
        """
        if self.runner.which(program="pipx") is None:
            raise PrerequisiteMissingError(program="pipx")

    def ls_remote(self, *, repo_url: str, tags: bool = False) -> str:
        """Read remote refs without prompting, with a bounded transport wait.

        Args:
            repo_url: Repository URL, never populated with a token.
            tags: Read release tags rather than all refs.

        Returns:
            Git's output.

        Raises:
            subprocess.CalledProcessError: The repository is inaccessible.
            subprocess.TimeoutExpired: Git exceeds the deadline.
            OSError: Git cannot be started.
        """
        options: list[str] = ["--tags", "--refs"] if tags else []
        args: list[str] = ["git", "ls-remote", *options, repo_url]
        completed: CompletedCommand = self.runner.run(
            args=args,
            env=self.git_environment(),
            capture_output=True,
            timeout_seconds=self.REMOTE_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            raise subprocess.CalledProcessError(
                returncode=completed.returncode, cmd=args, output=completed.stdout
            )
        return completed.stdout

    def latest_release_tag(self, *, repo_url: str) -> str:
        """Return the highest vX.Y.Z tag published on ``repo_url``."""
        return self.highest_release_tag(
            output=self.ls_remote(repo_url=repo_url, tags=True), repo_url=repo_url
        )

    def highest_release_tag(self, *, output: str, repo_url: str) -> str:
        """Pick the numerically highest vX.Y.Z tag from ls-remote output.

        Args:
            output: Git ls-remote tag output.
            repo_url: Source used for the no-release diagnostic.

        Returns:
            The highest release tag.

        Raises:
            NoReleaseTagError: The output has no release tag.
        """
        versions: list[tuple[tuple[int, int, int], str]] = []
        for line in output.splitlines():
            tag: str = line.rsplit("refs/tags/", 1)[-1].strip()
            if (match := self._VERSION_TAG_RE.match(tag)) is not None:
                versions.append(((int(match[1]), int(match[2]), int(match[3])), tag))
        if not versions:
            raise NoReleaseTagError(repo_url=repo_url)
        return max(versions)[1]

    def install(self, *, source: PipxGitSource, ref: str) -> None:
        """pipx install --force from git, then warn if ~/.local/bin is off PATH.

        Args:
            source: Repository, subdirectory and optional package index.
            ref: Branch, tag or commit to install.

        Raises:
            subprocess.CalledProcessError: pipx exits non-zero.
            OSError: pipx cannot be started.
        """
        env: dict[str, str] = self._pipx_environment(source=source)
        args: list[str] = [
            "pipx",
            "install",
            "--force",
            "--python",
            self.pinned_python(),
            source.requirement(ref=ref),
        ]
        completed: CompletedCommand = self.runner.run(
            args=args, env=env, capture_output=False, timeout_seconds=None
        )
        if completed.returncode != 0:
            raise subprocess.CalledProcessError(returncode=completed.returncode, cmd=args)
        self.warn_when_local_bin_missing()

    def installed_version(self, *, package: str) -> str | None:
        """Return the pipx-installed version of package, or None when pipx does not list it.

        Raises:
            subprocess.CalledProcessError: ``pipx list`` exits non-zero.
            ValueError: Its output is not the expected JSON.
            OSError: pipx cannot be started.
        """
        args: list[str] = ["pipx", "list", "--json"]
        completed: CompletedCommand = self.runner.run(
            args=args, env=self.environ, capture_output=True, timeout_seconds=None
        )
        if completed.returncode != 0:
            raise subprocess.CalledProcessError(
                returncode=completed.returncode, cmd=args, output=completed.stdout
            )
        try:
            venv: dict[str, Any] | None = json.loads(completed.stdout).get("venvs", {}).get(package)
            return None if venv is None else str(venv["metadata"]["main_package"]["package_version"])
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("pipx list --json has an unexpected shape") from error

    def pinned_python(self) -> str:
        """Concrete pyenv interpreter for the pinned version, else python3.11 on PATH, else sys.executable.

        PYENV_ROOT and SLO_PYTHON_VERSION are read through config.cfg (process environment,
        then slo's saved settings), not through ``self.environ``, as ``slo update`` always has.
        """
        root: str | None = _cfg("PYENV_ROOT") or self._pyenv_root()
        if root:
            candidate: Path = Path(root) / "versions" / self._pinned_python_version() / "bin" / "python3.11"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        return self.runner.which(program="python3.11") or sys.executable

    def _pinned_python_version(self) -> str:
        return _cfg("SLO_PYTHON_VERSION") or self.PINNED_PYTHON_VERSION

    def _pyenv_root(self) -> str | None:
        if self.runner.which(program="pyenv") is None:
            return None
        try:
            completed: CompletedCommand = self.runner.run(
                args=["pyenv", "root"], env=self.environ, capture_output=True, timeout_seconds=None
            )
        except OSError:
            return None
        if completed.returncode != 0:
            return None
        return completed.stdout.strip() or None

    def git_environment(self) -> dict[str, str]:
        """Return a copy of the environment preserving Git auth but preventing prompts and stalled fetches."""
        env: dict[str, str] = dict(self.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env.setdefault("GIT_HTTP_LOW_SPEED_LIMIT", "1")
        env.setdefault("GIT_HTTP_LOW_SPEED_TIME", "30")
        return env

    def _pipx_environment(self, *, source: PipxGitSource) -> dict[str, str]:
        """Git environment plus the uv workaround and the source's package index.

        pipx picks a uv backend whenever any ``uv`` is on PATH without checking it runs,
        so a stale pyenv shim would abort the install. The index goes ahead of extra
        indexes the caller already configured.
        """
        env: dict[str, str] = self.git_environment()
        if "PIPX_DEFAULT_BACKEND" not in env and self._uv_present_but_broken():
            env["PIPX_DEFAULT_BACKEND"] = "pip"
        if source.package_index_url:
            for name in ("PIP_EXTRA_INDEX_URL", "UV_EXTRA_INDEX_URL"):
                env[name] = " ".join(url for url in (source.package_index_url, env.get(name, "")) if url)
        return env

    def _uv_present_but_broken(self) -> bool:
        if self.runner.which(program="uv") is None:
            return False
        try:
            completed: CompletedCommand = self.runner.run(
                args=["uv", "--version"], env=self.environ, capture_output=True, timeout_seconds=None
            )
        except OSError:
            return True
        return completed.returncode != 0

    def warn_when_local_bin_missing(self) -> None:
        """Warn on stderr if the local executable directory is absent from PATH."""
        local_bin: str = str(Path.home() / ".local" / "bin")
        if local_bin in self.environ.get("PATH", "").split(os.pathsep):
            return
        print(
            "⚠ ~/.local/bin is not on your PATH.\n"
            "Add it to your shell config and restart your shell:\n"
            "  echo 'export PATH=\"$HOME/.local/bin:$PATH\"' >> ~/.zshrc\n"
            "Or run: pipx ensurepath",
            file=sys.stderr,
        )
